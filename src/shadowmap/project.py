"""Real-side operations shared by the command line and the local web page."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .config import ShadowConfig, TableKey, load_config, query_sources
from .env_guard import LeakGuard, real_env_values
from .errors import ConfigError, NotGeneratedError, UnknownIdentifierError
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
        raise NotGeneratedError(f"{path} not found, run `shadowmap generate` first")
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
        ctx = cls(
            config, base, Rewriter(config, PseudonymStore.load(base / ".shadowmap" / "pseudonyms.json"))
        )
        ctx.rewriter.models = ctx.models  # dbt refs read the other query files
        return ctx

    def guard(self) -> LeakGuard:
        """The full guard for output sent to the agent: real names, real environment values, secrets."""
        return LeakGuard(self.config, real_env_values(self.config, self.base))

    def query_files(self) -> dict[str, tuple[Path, str]]:
        """Real query files by stem, with their dialect."""
        out: dict[str, tuple[Path, str]] = {}
        for path, dialect in query_sources(self.config, self.base).items():
            if path.stem in out:
                raise ConfigError(f"two query files are named {path.stem!r}")
            out[path.stem] = (path, dialect)
        return out

    def query_paths(self) -> dict[str, Path]:
        return {stem: path for stem, (path, _) in self.query_files().items()}

    def dialects(self) -> dict[str, str]:
        return {stem: dialect for stem, (_, dialect) in self.query_files().items()}

    def models(self) -> dict[str, str]:
        """SQL query files by stem: the dbt models a ref can name."""
        return {s: p.read_text(encoding="utf-8") for s, p in self.query_paths().items() if p.suffix == ".sql"}

    def queries(self) -> dict[str, str]:
        return {stem: path.read_text(encoding="utf-8") for stem, path in self.query_paths().items()}

    def queries_within(self, tables: set[TableKey]) -> dict[str, str]:
        """Queries whose every table is available."""
        dialects = self.dialects()
        return {
            name: sql
            for name, sql in self.queries().items()
            if all(s.reads <= tables for s in self.rewriter.using(dialects[name]).analyze(sql, "real"))
        }

    def triples(self, queries: dict[str, str]) -> list[tuple[str, str, str]]:
        dialects = self.dialects()
        return [(name, sql, dialects.get(name, self.config.real_dialect)) for name, sql in queries.items()]

    def lineage(self) -> Lineage:
        return Lineage.build(self.config, self.triples(self.queries()), self.rewriter)

    def dialect_for(self, target: Path | None, fake_sql: str) -> str:
        """Dialect of a real file: its query pattern's, else that of the databases the SQL reads."""
        if target is not None:
            known = {p: d for p, d in query_sources(self.config, self.base).items()}
            if target.resolve() in known:
                return known[target.resolve()]
        reads: set[TableKey] = set()
        for statement in self.rewriter.analyze(fake_sql, "fake"):
            reads |= statement.reads | ({statement.target} if statement.target else set())
        found = {
            self.config.schema_dialect(self.config.tables[k][0]) for k in reads if k in self.config.tables
        }
        if len(found) > 1:
            raise ConfigError(
                f"the query reads tables from databases of different dialects ({', '.join(sorted(found))})"
            )
        return found.pop() if found else self.config.real_dialect

    def scope(self, workspace: Path) -> ShadowConfig:
        """Mapping restricted to the tables the workspace was generated with (it may be a slice)."""
        try:
            data = json.loads((workspace / MANIFEST).read_text(encoding="utf-8"))
            names = {t["table"] for t in data["tables"]}
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise NotGeneratedError(
                f"{workspace} has no valid manifest, run `shadowmap generate` first"
            ) from e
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
            part = Lineage.build(self.config, self.triples(queries), self.rewriter).slice(table, depth)
            scope = self.config.subset(part.tables)
            queries = self.queries_within(part.tables)
        # The guard and the rewriter keep the full vocabulary, even when the workspace is a slice.
        guard = self.guard()
        counts = build_workspace(
            scope, out, self.base, guard.real_values, queries, self.rewriter, guard, force, self.dialects()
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
            return review(scope, self.rewriter, con, workspace, self.base, new_dir, self.dialect_for)

    def apply(self, workspace: Path, item: FileReview) -> Path:
        if not item.applicable or item.target is None:
            raise ConfigError(f"{item.name} cannot be applied: it failed its checks")
        item.target.parent.mkdir(parents=True, exist_ok=True)
        item.target.write_text(item.real_sql, encoding="utf-8")
        mark_applied(self.base, workspace, item)
        return item.target

    def coverage(self, paths: list[Path] | None = None) -> Coverage:
        result = Coverage()
        known = {p: d for p, d in self.query_files().values()} if paths is None else {}
        for path in paths if paths is not None else list(known):
            result.total += 1
            try:
                dialect = known.get(path) or query_sources_dialect(self, path)
                self.rewriter.using(dialect).forward(path.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001 - any failure is counted, none stops the run
                result.failures.append(Failure(path, failure_kind(e), str(e)))
        return result


def query_sources_dialect(ctx: Context, path: Path) -> str:
    """Dialect of a file given on the command line: its query pattern's, else the mapping's."""
    try:
        return query_sources(ctx.config, ctx.base).get(path.resolve(), ctx.config.real_dialect)
    except ConfigError:
        return ctx.config.real_dialect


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
