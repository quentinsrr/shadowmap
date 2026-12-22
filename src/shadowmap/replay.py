"""Shadow/replay protocol: nothing reaches a real executor before the shadow check passes."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Literal

import duckdb
from sqlglot import exp

from .config import QueryContract, ShadowConfig
from .contracts import Report, check_query
from .errors import ReplayError
from .rewriter import Rewriter


@dataclass(frozen=True)
class ReplayRequest:
    fake_sql: str
    real_sql: str  # private: real side only
    report: Report
    read_only: bool
    digest: str  # binds the real SQL to the mock SQL that was validated


@dataclass(frozen=True)
class ReplayResult:
    status: Literal["dry-run", "executed"]
    detail: str
    rows: list[tuple[Any, ...]] | None = None


def _digest(fake_sql: str, real_sql: str) -> str:
    return hashlib.sha256(f"{fake_sql}\0{real_sql}".encode()).hexdigest()


def prepare(
    con: duckdb.DuckDBPyConnection,
    config: ShadowConfig,
    rewriter: Rewriter,
    fake_sql: str,
    contract: QueryContract | None = None,
) -> ReplayRequest:
    """Run the shadow check, then translate. A failed check leaves `real_sql` empty."""
    report = check_query(con, config, fake_sql, contract, rewriter)
    real_sql = rewriter.reverse(fake_sql) if report.ok else ""
    read_only = report.ok and all(isinstance(t, exp.Query) for t in rewriter.parse(fake_sql, "fake"))
    return ReplayRequest(fake_sql, real_sql, report, read_only, _digest(fake_sql, real_sql))


class RealExecutor(ABC):
    """Template for real-side execution. Subclasses implement `_execute`; the gate is not optional."""

    def __init__(self, rewriter: Rewriter, allow_writes: bool = False) -> None:
        self.rewriter = rewriter
        self.allow_writes = allow_writes

    def replay(self, request: ReplayRequest) -> ReplayResult:
        if not request.report.ok:
            raise ReplayError("replay refused: the shadow check failed")
        if request.digest != _digest(request.fake_sql, request.real_sql):
            raise ReplayError("replay refused: the request was modified after validation")
        if self.rewriter.reverse(request.fake_sql) != request.real_sql:
            raise ReplayError("replay refused: the real SQL does not come from the validated mock SQL")
        read_only = all(isinstance(t, exp.Query) for t in self.rewriter.parse(request.real_sql, "real"))
        if not read_only and not self.allow_writes:
            raise ReplayError("replay refused: writes are disabled for this executor")
        return self._execute(request)

    @abstractmethod
    def _execute(self, request: ReplayRequest) -> ReplayResult:
        """Run `request.real_sql` with credentials owned by the real side."""


class DryRunReplayExecutor(RealExecutor):
    """Goes through every gate and stops there: it holds no connection."""

    def _execute(self, request: ReplayRequest) -> ReplayResult:
        kind = "read-only" if request.read_only else "write"
        return ReplayResult("dry-run", f"{kind} statement accepted, nothing was executed on the real side")
