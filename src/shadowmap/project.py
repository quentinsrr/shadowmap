"""Real-side operations shared by the command line and the local web page."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .config import ShadowConfig, TableKey, load_config, sql_files
from .env_guard import LeakGuard, real_env_values
from .errors import ConfigError, UnknownIdentifierError
from .lineage import Lineage
from .pseudonyms import PseudonymStore
from .review import FileReview, mark_applied, review, save_baseline
from .rewriter import Rewriter
from .synth_db import open_sandbox
from .workspace import DATABASE, MANIFEST, build_workspace

MARKERS_VARIABLE = "SHADOWMAP_AGENT_MARKERS"
REFUSAL = (
    "this command reads the real side and an agent session is detected ({}). "
    "Run it yourself in a terminal outside the agent."
)


def agent_session(markers: list[str] | tuple[str, ...] = ()) -> str | None:
    """Name of the first marker variable present: markers come from the config and SHADOWMAP_AGENT_MARKERS."""
    names = [*markers, *os.environ.get(MARKERS_VARIABLE, "").replace(",", " ").split()]
    return next((n for n in names if n in os.environ), None)


def guard_warnings(guard: LeakGuard) -> list[str]:
    """What the guard cannot check. Names real things: show it on the real side only."""
    out = []
    if guard.unchecked:
        out.append(f"real values too short to be searched: {', '.join(guard.unchecked)}")
    if guard.unscanned:
        out.append(f"real names too common to be searched in text files: {', '.join(guard.unscanned)}")
    return out


def database(workspace: Path) -> Path:
    path = workspace / DATABASE
    if not path.is_file():
        raise ConfigError(f"{path} not found, run `shadowmap generate` first")
    return path


@dataclass
class Context:
    config: ShadowConfig
    base: Path
    rewriter: Rewriter

    @classmethod
    def load(cls, path: Path, agent_safe: bool = False) -> Context:
        config = load_config(path)
        if not agent_safe and (marker := agent_session(config.agent.markers)):
            raise ConfigError(REFUSAL.format(marker))
        base = path.resolve().parent
        return cls(
            config, base, Rewriter(config, PseudonymStore.load(base / ".shadowmap" / "pseudonyms.json"))
        )

    def guard(self) -> LeakGuard:
        return LeakGuard(self.config, real_env_values(self.config, self.base))

    def query_paths(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for path in sql_files(self.config, self.base):
            if path.stem in out:
                raise ConfigError(f"two query files are named {path.stem!r}")
            out[path.stem] = path
        return out

    def queries(self) -> dict[str, str]:
        return {stem: path.read_text(encoding="utf-8") for stem, path in self.query_paths().items()}

    def queries_within(self, tables: set[TableKey]) -> dict[str, str]:
        """Queries whose every table is available."""
        return {
            name: sql
            for name, sql in self.queries().items()
            if all(s.reads <= tables for s in self.rewriter.analyze(sql, "real"))
        }

    def lineage(self) -> Lineage:
        return Lineage.build(self.config, self.queries().items(), self.rewriter)

    def scope(self, workspace: Path) -> ShadowConfig:
        """Mapping restricted to the tables the workspace was generated with (it may be a slice)."""
        try:
            data = json.loads((workspace / MANIFEST).read_text(encoding="utf-8"))
            names = {t["table"] for t in data["tables"]}
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise ConfigError(f"{workspace} has no valid manifest, run `shadowmap generate` first") from e
        return self.config.subset(
            {k for k, (s, t) in self.config.tables.items() if f"{s.fake}.{t.fake}" in names}
        )

    # ---- operations ----------------------------------------------------------------------------
    def generate(
        self, out: Path, table: str | None = None, depth: int = 1, force: bool = False
    ) -> tuple[dict[str, int], int]:
        """Build the workspace. Returns row counts by fake table and the number of query files."""
        queries, scope = self.queries(), self.config
        if table:
            part = Lineage.build(self.config, queries.items(), self.rewriter).slice(table, depth)
            scope = self.config.subset(part.tables)
            queries = self.queries_within(part.tables)
        # The guard and the rewriter keep the full vocabulary, even when the workspace is a slice.
        guard = self.guard()
        counts = build_workspace(
            scope, out, self.base, guard.real_values, queries, self.rewriter, guard, force
        )
        self.rewriter.store.save()
        paths = self.query_paths()
        save_baseline(self.base, out, {stem: paths[stem] for stem in queries}, self.rewriter)
        return counts, len(queries)

    def review(self, workspace: Path) -> list[FileReview]:
        guard = self.guard()
        guard.enforce(guard.scan_tree(workspace))
        scope = self.scope(workspace)
        paths = list(self.query_paths().values())
        new_dir = paths[0].parent if paths else self.base / "sql"
        with open_sandbox(database(workspace), scope) as con:
            return review(scope, self.rewriter, con, workspace, self.base, new_dir)

    def apply(self, workspace: Path, item: FileReview) -> Path:
        if not item.applicable or item.target is None:
            raise ConfigError(f"{item.name} cannot be applied: it failed its checks")
        item.target.parent.mkdir(parents=True, exist_ok=True)
        item.target.write_text(item.real_sql, encoding="utf-8")
        mark_applied(self.base, workspace, item)
        return item.target

    def coverage(self, paths: list[Path] | None = None) -> Coverage:
        result = Coverage()
        for path in paths if paths is not None else list(self.query_paths().values()):
            result.total += 1
            try:
                self.rewriter.forward(path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001 - any failure is counted, none stops the run
                result.failures.append(Failure(path, failure_kind(e), str(e)))
        return result


def failure_kind(error: Exception) -> str:
    """Category of a failure that names nothing real: safe to share."""
    kind = type(error).__name__
    if isinstance(error, UnknownIdentifierError) and str(error).startswith("function "):
        return f"{kind} (function)"
    return kind


@dataclass
class Failure:
    path: Path
    kind: str
    message: str  # names real things


@dataclass
class Coverage:
    total: int = 0
    failures: list[Failure] = field(default_factory=list)

    @property
    def kinds(self) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        for f in self.failures:
            counts[f.kind] = counts.get(f.kind, 0) + 1
        return sorted(counts.items(), key=lambda c: (-c[1], c[0]))
