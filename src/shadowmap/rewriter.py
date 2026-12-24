"""Bidirectional SQL rewriting on the sqlglot AST.

Every translation is translated back before it is returned. A construct that a dialect cannot express,
or that would come back different, raises instead of silently changing the query.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

import sqlglot
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError

from . import dbt
from .config import DBT_YAML, MONGODB, ShadowConfig
from .dialects import builtins, canonical, sqlglot_name
from .env_guard import LeakGuard
from .errors import ShadowmapError, UnsupportedSQLError
from .pseudonyms import Direction, Names, PseudonymStore
from .resolver import Resolver, Statement

if TYPE_CHECKING:
    from .mongo import MongoRewriter

Side = Literal["real", "fake"]
MOCK_DIALECT = "duckdb"


def _comparable(tree: exp.Expr) -> exp.Expr:
    """Identifiers are matched case-insensitively, so case and quoting are not differences."""
    tree = tree.copy()
    for ident in tree.find_all(exp.Identifier):
        ident.set("this", ident.name.lower())
        ident.set("quoted", False)
    for node in tree.find_all(exp.JSONExtract, exp.JSONExtractScalar):
        node.set("only_json_types", None)  # `->>` or its function form: the same extraction
    return tree


class Rewriter:
    """Public API: `forward` (real to fake) and `reverse` (fake to real).

    Its own `LeakGuard` holds only the mapping: it catches real names left in a translation. Real values and
    secrets are checked by the entry points (`Context.guard()`, the MCP server). See docs/architecture.md.
    """

    suffix = ".sql"

    def __init__(self, config: ShadowConfig, store: PseudonymStore | None = None) -> None:
        self.config = config
        self.store = store if store is not None else PseudonymStore()
        self._guard = LeakGuard(config)
        self._siblings: dict[str, Any] = {config.real_dialect: self}
        #: Real dbt models by name (file stem), read on demand; set by the project.
        self.models: Callable[[], dict[str, str]] = dict

    @property
    def dialect(self) -> str:
        return self.config.real_dialect

    def using(self, dialect: str | None) -> Rewriter | MongoRewriter:
        """The same mapping and pseudonyms, for real SQL written in another dialect.

        `mongo` and `dbt_yaml` are imported here, on first use, to keep start-up fast; there is no cycle.
        """
        if not dialect:
            return self
        key = dialect.lower()
        if key == DBT_YAML and key not in self._siblings:
            from .dbt_yaml import DbtYamlRewriter

            self._siblings[key] = DbtYamlRewriter(self._siblings[self.config.real_dialect])
        if key == MONGODB and key not in self._siblings:
            from .mongo import MongoRewriter

            self._siblings[key] = MongoRewriter(self.config, self.store, self._siblings)
        if key not in self._siblings:
            sibling = Rewriter(self.config.model_copy(update={"real_dialect": key}), self.store)
            sibling._siblings = self._siblings
            sibling.models = self.models
            self._siblings[key] = sibling
        return self._siblings[key]

    def _dialect(self, side: Side) -> str:
        return sqlglot_name(self.config.real_dialect) if side == "real" else MOCK_DIALECT

    def parse(self, sql: str, side: Side) -> list[exp.Expr]:
        try:
            trees = [t for t in sqlglot.parse(sql, dialect=self._dialect(side)) if t is not None]
        except (SqlglotError, ValueError) as e:
            # sqlglot messages quote the query, which may come from the real side.
            detail = ""
            errors = getattr(e, "errors", None)
            if errors:
                first = errors[0]
                detail = f" at line {first.get('line')}, column {first.get('col')}"
            raise UnsupportedSQLError(f"cannot parse the SQL{detail} (templating is not supported)") from None
        trees = [t for t in trees if not isinstance(t, exp.Semicolon)]
        if side == "real":
            trees = [canonical(t, self.config.real_dialect) for t in trees]
        if not trees:
            raise UnsupportedSQLError("no SQL statement found")
        return trees

    def _render(self, tree: exp.Expr, side: Side, comments: bool = False) -> str:
        dialect = self._dialect(side)
        try:
            return tree.sql(dialect, pretty=True, comments=comments, unsupported_level=ErrorLevel.RAISE)
        except SqlglotError:
            shown = self.config.real_dialect if side == "real" else MOCK_DIALECT
            raise UnsupportedSQLError(
                f"{tree.key.upper()} uses a construct that {shown} cannot express"
            ) from None

    def _scratch(self) -> PseudonymStore:
        return PseudonymStore(None, dict(self.store.aliases), dict(self.store.literals))

    def scratch(self) -> Rewriter:
        """The same rewriter on a copy of the pseudonyms: checks must not record anything."""
        other = Rewriter(self.config, self._scratch())
        other.models = self.models
        return other

    def analyze(self, sql: str, side: Side) -> list[Statement]:
        """Resolve every statement without rendering it. The pseudonym store is left untouched."""
        if dbt.is_template(sql):
            return dbt.analyze(self, sql, side)
        direction: Direction = "forward" if side == "real" else "reverse"
        return [Resolver(self.config, direction, self._scratch()).run(t) for t in self.parse(sql, side)]

    def _step(
        self, tree: exp.Expr, direction: Direction, store: PseudonymStore, comments: bool = False
    ) -> tuple[str, bool]:
        resolver = Resolver(self.config, direction, store)
        resolver.run(tree)
        return self._render(tree, "fake" if direction == "forward" else "real", comments), resolver.reshaped

    def _same(self, sql: str, reference: exp.Expr, side: Side) -> bool:
        """Is `sql` the `reference` tree after a trip through the other dialect, renaming aside?

        The trip alone rewrites some forms (`IS NOT NULL`, `DATE '...'`): those are not losses.
        """
        other: Side = "fake" if side == "real" else "real"
        away = self._render(reference, other)
        expected = self._render(self.parse(away, other)[0], side)
        return _comparable(self.parse(sql, side)[0]) == _comparable(self.parse(expected, side)[0])

    def _check_functions(self, sql: str, side: Side) -> None:
        """sqlglot can emit a function the target dialect lacks (DATE_TRUNC as TIMESTAMP_TRUNC on Oracle)."""
        dialect = MOCK_DIALECT if side == "fake" else self.config.real_dialect
        known = builtins(dialect)
        if not known:
            return
        declared = {n.upper() for pair in self.config.functions.items() for n in pair}
        for node in self.parse(sql, side)[0].find_all(exp.Func):
            head = node.sql(self._dialect(side)).split("(", 1)[0].strip()
            if head and head.replace("_", "").replace(".", "").isalnum() and " " not in head:
                name = head.upper()
                if name not in known and name not in declared and not head[0].isdigit():
                    raise UnsupportedSQLError(
                        f"{dialect} has no function {head}: rewrite this part or declare it under `functions`"
                    )

    def _forward_one(self, tree: exp.Expr) -> str:
        source = tree.copy()
        fake, reshaped = self._step(tree, "forward", self.store)
        self._check_functions(fake, "fake")
        store = self._scratch()
        real, _ = self._step(self.parse(fake, "fake")[0], "reverse", store)
        # The way back must be writable too, or the agent's unchanged file could not be reversed.
        self._check_functions(real, "real")
        if reshaped:
            # Added qualifiers and aliases come back too: check stability instead of equality.
            again, _ = self._step(self.parse(real, "real")[0], "forward", store)
            faithful = self._same(again, self.parse(fake, "fake")[0], "fake")
        else:
            faithful = self._same(real, source, "real")
        if not faithful:
            raise UnsupportedSQLError(f"{tree.key.upper()} does not survive the round trip")
        return fake

    def _reverse_one(self, tree: exp.Expr) -> str:
        real, _ = self._step(tree.copy(), "reverse", self.store)
        self._check_functions(real, "real")
        store = self._scratch()
        # The agent's own aliases get pseudonyms here, so stability is checked on the real side.
        try:
            fake, _ = self._step(self.parse(real, "real")[0], "forward", store)
            again, _ = self._step(self.parse(fake, "fake")[0], "reverse", store)
        except ShadowmapError:
            # Its message would quote real names to the agent: only the outcome is told.
            raise UnsupportedSQLError(f"{tree.key.upper()} does not survive the round trip") from None
        if not self._same(again, self.parse(real, "real")[0], "real"):
            raise UnsupportedSQLError(f"{tree.key.upper()} does not survive the round trip")
        return self._step(tree, "reverse", self.store, comments=True)[0]

    def forward(self, sql: str) -> str:
        # Comments are free text: they never cross from the real side to the agent.
        if dbt.is_template(sql):
            return dbt.forward(self, sql)
        out = ";\n\n".join(self._forward_one(t) for t in self.parse(sql, "real")) + ";\n"
        self._guard.enforce(self._guard.scan_text(out, "rewritten SQL"))
        return out

    def reverse(self, sql: str) -> str:
        if dbt.is_template(sql):
            return dbt.reverse(self, sql)
        return ";\n\n".join(self._reverse_one(t) for t in self.parse(sql, "fake")) + ";\n"

    def normalize(self, sql: str, side: Side = "real") -> str:
        """Canonical rendering, used to compare queries regardless of layout and comments."""
        if dbt.is_template(sql):
            return dbt.normalize(self, sql, side)
        return ";\n\n".join(self._render(t, side) for t in self.parse(sql, side)) + ";\n"

    def file_name(self, stem: str) -> str:
        """File names carry business meaning too: translate them like aliases."""
        return Names(self.config, "forward", self.store).alias(stem)
