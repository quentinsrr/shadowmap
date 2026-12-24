"""Review of the agent's work: what changed in the workspace, checked and translated back.

The baseline (what was handed to the agent) lives on the private side, where the agent cannot rewrite it.
"""

from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import duckdb

from .config import MONGODB, ShadowConfig
from .contracts import Report, check_mongo, check_properties, check_query
from .errors import ConfigError, ShadowmapError
from .rewriter import Rewriter

Status = Literal["unchanged", "modified", "new", "deleted"]
MONGO_SUFFIX = ".json"
SUFFIXES = (".sql", MONGO_SUFFIX, ".yml")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def baseline_path(private_dir: Path, workspace: Path) -> Path:
    key = hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()[:16]
    return private_dir / ".shadowmap" / "baselines" / f"{key}.json"


def save_baseline(private_dir: Path, workspace: Path, sources: dict[str, Path], rewriter: Rewriter) -> None:
    """`sources` maps real stems to real files. Records the fake file each one became."""
    files = {}
    for stem, real in sources.items():
        for suffix in SUFFIXES:
            name = f"{rewriter.file_name(stem)}{suffix}"
            fake = workspace / "sql" / name
            if fake.is_file():
                files[name] = {"real": str(real.resolve()), "sha": _digest(fake.read_text(encoding="utf-8"))}
    path = baseline_path(private_dir, workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"workspace": str(workspace.resolve()), "files": files}, indent=2), encoding="utf-8"
    )


def load_baseline(private_dir: Path, workspace: Path) -> dict:
    path = baseline_path(private_dir, workspace)
    if not path.is_file():
        raise ConfigError(f"no baseline for {workspace}: it was not generated from this mapping")
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class FileReview:
    name: str  # file name in the workspace (fake side)
    status: Status
    target: Path | None = None  # real file to write
    report: Report | None = None
    real_sql: str = ""
    diff: str = ""
    error: str = ""
    dialect: str = ""  # of the real file

    @property
    def applicable(self) -> bool:
        return (
            self.status in ("modified", "new")
            and self.report is not None
            and self.report.ok
            and not self.error
        )


def stray_queries(workspace: Path) -> list[str]:
    """SQL files the agent left outside sql/: review does not see them."""
    return sorted(
        str(p.relative_to(workspace))
        for p in workspace.rglob("*.sql")
        if p.is_file() and p.parent != workspace / "sql" and p.name != "schema.sql"
    )


def review(
    config: ShadowConfig,
    rewriter: Rewriter,
    con: duckdb.DuckDBPyConnection,
    workspace: Path,
    private_dir: Path,
    new_dir: Path,
    dialect_of: Callable[[Path | None, str], str] | None = None,
) -> list[FileReview]:
    """Each file of `workspace/sql` against the baseline: checked, translated back, diffed with the real one.

    `dialect_of(real path, fake SQL)` picks the dialect of each real file; default: the mapping's.
    """
    baseline = load_baseline(private_dir, workspace)["files"]
    present = {
        p.name: p
        for p in sorted((workspace / "sql").iterdir() if (workspace / "sql").is_dir() else [])
        if p.suffix in SUFFIXES and p.is_file() and not p.is_symlink()
    }
    out: list[FileReview] = []
    for name in sorted(set(baseline) | set(present)):
        if name not in present:
            out.append(FileReview(name, "deleted", Path(baseline[name]["real"])))
            continue
        text = present[name].read_text(encoding="utf-8")
        item = _status(name, text, baseline, rewriter, new_dir)
        if item.status != "unchanged":
            _check(item, text, config, rewriter, con, workspace)
            if item.report is not None and item.report.ok:
                _translate(item, text, rewriter, dialect_of)
            _diff(item, rewriter)
        out.append(item)
    return out


def _status(name: str, text: str, baseline: dict, rewriter: Rewriter, new_dir: Path) -> FileReview:
    if name in baseline:
        if _digest(text) == baseline[name]["sha"]:
            return FileReview(name, "unchanged")
        return FileReview(name, "modified", Path(baseline[name]["real"]))
    # A file created by the agent: its name may be a pseudonym of a real name, or the agent's own.
    stem = rewriter.store.aliases.get(Path(name).stem.lower(), Path(name).stem)
    return FileReview(name, "new", new_dir / f"{stem}{Path(name).suffix}")


def _check(
    item: FileReview,
    text: str,
    config: ShadowConfig,
    rewriter: Rewriter,
    con: duckdb.DuckDBPyConnection,
    workspace: Path,
) -> None:
    """Run the file on the mock data (SQL) or check its structure (MongoDB, dbt properties)."""
    if item.name.endswith(MONGO_SUFFIX):
        item.report = check_mongo(config, rewriter, text, item.name, workspace)
    elif item.name.endswith(".yml"):
        item.report = check_properties(rewriter, text, item.name)
    else:
        target = item.target
        contract = next((c for c in config.contracts if c.name == target.stem), None) if target else None
        item.report = check_query(con, config, text, contract, rewriter, item.name)


def _translate(
    item: FileReview, text: str, rewriter: Rewriter, dialect_of: Callable[[Path | None, str], str] | None
) -> None:
    """The real version of a file that passed its checks."""
    try:
        if item.name.endswith(MONGO_SUFFIX):
            item.dialect = MONGODB
        elif item.name.endswith(".yml"):
            item.dialect = "dbt"
        else:
            item.dialect = dialect_of(item.target, text) if dialect_of else rewriter.dialect
        item.real_sql = rewriter.using(item.dialect).reverse(text)
    except ShadowmapError as e:
        item.error = str(e)


def _diff(item: FileReview, rewriter: Rewriter) -> None:
    """Unified diff between the real file (normalized when possible) and the agent's version."""
    if not item.real_sql or item.target is None:
        return
    before = item.target.read_text(encoding="utf-8") if item.target.is_file() else ""
    if before:
        try:
            before = rewriter.using(item.dialect).normalize(before)
        except ShadowmapError:
            pass
    item.diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            item.real_sql.splitlines(keepends=True),
            str(item.target),
            f"{item.target} (agent)",
        )
    )


def mark_applied(private_dir: Path, workspace: Path, item: FileReview) -> None:
    path = baseline_path(private_dir, workspace)
    data = json.loads(path.read_text(encoding="utf-8"))
    fake = (workspace / "sql" / item.name).read_text(encoding="utf-8")
    assert item.target is not None  # only applied files are marked
    data["files"][item.name] = {"real": str(item.target.resolve()), "sha": _digest(fake)}
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
