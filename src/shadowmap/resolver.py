"""Scope resolution: renames every identifier of a statement and records what it reads and writes.

It fails closed: an identifier that no rule handled raises instead of passing through.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, TypeGuard

from sqlglot import exp, jsonpath
from sqlglot.errors import SqlglotError

from .config import GENERATED, SAFE_NAME, ColumnKey, ShadowConfig, TableKey
from .dialects import builtins
from .errors import AmbiguousIdentifierError, CollisionError, UnknownIdentifierError, UnsupportedSQLError
from .pseudonyms import Direction, Names, PseudonymStore

MOCK_DIALECT = "duckdb"

NO_ORIGIN: frozenset[ColumnKey] = frozenset()
COMPARISONS = (exp.EQ, exp.NEQ, exp.In, exp.NullSafeEQ, exp.NullSafeNEQ)
TECHNICAL = {
    "unit": "unit",
    "format": "format",
    "zone": "zone",
    "modifiers": "flags",
    "flag": "flags",
    "parameters": "flags",
}


JSON_REFUSED = {"bigquery", "snowflake"}
JSONB_PATH_CALLS = {"JSONB_EXTRACT_PATH", "JSONB_EXTRACT_PATH_TEXT"}
JSON_CALLS = {"JSON_VALUE", "JSON_QUERY", "JSON_EXISTS"}
JSON_EXTRACTS = (exp.JSONExtract, exp.JSONExtractScalar, exp.JSONValue)


def _json_arg(node: exp.Expr) -> str:
    return "path" if isinstance(node, exp.JSONValue) else "expression"


@dataclass
class Out:
    """A visible column: its name on both sides and the base columns it derives from."""

    src: str
    dst: str
    origins: frozenset[ColumnKey] = NO_ORIGIN
    direct: ColumnKey | None = None  # set when the column is an unmodified base column
    ambiguous: bool = False
    conflict: bool = False


@dataclass
class Source:
    label: str
    columns: dict[str, Out]
    table: TableKey | None = None
    db: tuple[str, str] | None = None  # (source-side schema, translated schema)


@dataclass
class Scope:
    outer: Scope | None = None
    sources: dict[str, Source] = field(default_factory=dict)
    aliases: dict[str, Out] = field(default_factory=dict)
    merged: set[str] = field(default_factory=set)  # columns joined with USING

    def add(self, name: str, source: Source) -> None:
        if name.lower() in self.sources:
            raise AmbiguousIdentifierError(f"source {name!r} appears twice in the same scope, alias it")
        if any(s.label.lower() == source.label.lower() for s in self.sources.values()):
            raise CollisionError(f"source {name!r} gets the same translated name as another source, alias it")
        self.sources[name.lower()] = source


Ctes = dict[str, tuple[str, list[Out]]]


@dataclass
class Statement:
    """What a statement reads, returns and writes, in real names."""

    reads: set[TableKey] = field(default_factory=set)
    outputs: list[Out] = field(default_factory=list)
    target: TableKey | None = None
    writes: list[tuple[ColumnKey, frozenset[ColumnKey]]] = field(default_factory=list)


def _as_columns(outs: Iterable[Out]) -> dict[str, Out]:
    columns: dict[str, Out] = {}
    by_dst: dict[str, Out] = {}
    for o in outs:
        if not o.src:
            continue
        o = Out(o.src, o.dst, o.origins, o.direct)
        twin = columns.get(o.src.lower())
        if twin:
            twin.ambiguous = True
            continue
        other = by_dst.setdefault(o.dst.lower(), o)
        if other is not o:
            other.conflict = o.conflict = True
        columns[o.src.lower()] = o
    return columns


class Resolver:
    """Translates one statement in place."""

    def __init__(self, config: ShadowConfig, direction: Direction, store: PseudonymStore) -> None:
        self.config = config
        self.forward = direction == "forward"
        self.names = Names(config, direction, store)
        pairs = config.functions.items()
        self.functions = {(r if self.forward else f).lower(): (f if self.forward else r) for r, f in pairs}
        self.by_schema: dict[TableKey, TableKey] = {}
        self.by_name: dict[str, list[TableKey]] = {}
        self.dst_count: dict[str, int] = {}
        for key, (s, t) in config.tables.items():
            src_s, src_t, dst_t = (s.real, t.real, t.fake) if self.forward else (s.fake, t.fake, t.real)
            self.by_schema[(src_s.lower(), src_t.lower())] = key
            self.by_name.setdefault(src_t.lower(), []).append(key)
            self.dst_count[dst_t.lower()] = self.dst_count.get(dst_t.lower(), 0) + 1
        self.done: set[int] = set()
        self.resolved: dict[int, Out] = {}  # id(Column node) -> what it denotes
        # Detached nodes stay referenced, so the ids stored above are never reused.
        self.detached: list[exp.Expr] = []
        self.info = Statement()
        self.builtins = builtins(MOCK_DIALECT if self.forward else config.real_dialect) | builtins(
            config.real_dialect if self.forward else MOCK_DIALECT
        )
        #: True once a qualifier or alias was added: the tree is equivalent to the source, not identical.
        self.reshaped = False

    # ---- helpers -------------------------------------------------------------------------------
    def _rename(self, ident: exp.Expr, name: str) -> None:
        ident.set("this", name)
        if not SAFE_NAME.match(name.lower()):
            ident.set("quoted", True)
        self.done.add(id(ident))

    def _new_ident(self, name: str) -> exp.Identifier:
        self.reshaped = True
        ident = exp.to_identifier(name)
        self.done.add(id(ident))
        return ident

    def _alias(self, ident: exp.Expr) -> tuple[str, str]:
        src = ident.name
        dst = self.names.alias(src, bool(ident.args.get("quoted")))
        self._rename(ident, dst)
        if GENERATED.match(src.lower()) and dst != dst.lower():
            ident.set("quoted", True)  # the original was case-sensitive
        return src, dst

    # ---- statements ----------------------------------------------------------------------------
    def run(self, tree: exp.Expr) -> Statement:
        if isinstance(tree, exp.Query):
            self.info.outputs = self.query(tree, {}, None)
        elif isinstance(tree, exp.Insert):
            self._insert(tree)
        elif isinstance(tree, exp.Update):
            self._update(tree)
        elif isinstance(tree, exp.Delete):
            self._delete(tree)
        elif isinstance(tree, exp.Merge):
            self._merge(tree)
        elif isinstance(tree, exp.Create) and tree.args.get("kind") in ("TABLE", "VIEW"):
            self._create(tree)
        else:
            raise UnsupportedSQLError(f"statement {tree.key.upper()} is not supported")
        for node in tree.walk():
            if isinstance(node, exp.Identifier) and id(node) not in self.done:
                parent = node.parent.key if node.parent else "root"
                raise UnsupportedSQLError(
                    f"identifier {node.name!r} in {parent.upper()} cannot be translated safely"
                )
        return self.info

    def _target(self, node: exp.Expr | None, scope: Scope) -> Source:
        if not isinstance(node, exp.Table):
            raise UnsupportedSQLError("the statement target must be a table")
        self._source(node, scope, {}, None)
        source = next(reversed(scope.sources.values()))
        if source.table is None:
            raise UnsupportedSQLError("the statement target must be a declared table")
        self.info.target = source.table
        return source

    def _target_column(self, ident: exp.Expr, target: Source) -> Out:
        out = target.columns.get(ident.name.lower())
        if out is None:
            raise UnknownIdentifierError(f"column {ident.name!r} is not declared in the target table")
        self._rename(ident, out.dst)
        return out

    def _write(self, out: Out, origins: frozenset[ColumnKey]) -> None:
        assert out.direct is not None
        self.info.writes.append((out.direct, origins))

    def _insert(self, node: exp.Insert) -> None:
        ctes = self._with(node, {}, None)
        scope = Scope()
        into = node.this
        target = self._target(into.this if isinstance(into, exp.Schema) else into, scope)
        if isinstance(into, exp.Schema):
            columns = [self._target_column(i, target) for i in into.expressions]
        else:
            columns = list(target.columns.values())
        body = node.expression
        if isinstance(body, exp.Values):
            for row in body.expressions:
                cells = row.expressions if isinstance(row, exp.Tuple) else [row]
                if len(cells) != len(columns):
                    raise UnsupportedSQLError(
                        "INSERT: the number of values differs from the number of columns"
                    )
                for out, cell in zip(columns, cells, strict=True):
                    self._write(out, self.expr(cell, Scope(), ctes, self._values_of(out)))
        elif isinstance(body, exp.Query):
            outs = self.query(body, ctes, None)
            if len(outs) != len(columns):
                raise UnsupportedSQLError("INSERT: the projection size differs from the number of columns")
            for out, o in zip(columns, outs, strict=True):
                self._write(out, o.origins)
        else:
            raise UnsupportedSQLError("INSERT needs VALUES or a query")
        self._rest(node, scope, ctes, {"with_", "this", "expression"})

    def _assign(self, node: exp.Expr, target: Source, scope: Scope, ctes: Ctes) -> None:
        if not isinstance(node, exp.EQ) or not isinstance(node.this, exp.Column):
            raise UnsupportedSQLError("only simple `column = expression` assignments are supported")
        left = node.this
        if left.args.get("table"):
            origins = self._column(left, scope)
            out = next((o for o in target.columns.values() if o.direct == origins.direct), None)
            if out is None:
                raise UnsupportedSQLError("assignment outside the target table")
        else:
            out = self._target_column(left.this, target)
        self._write(out, self.expr(node.expression, scope, ctes, self._values_of(out)))

    def _update(self, node: exp.Update) -> None:
        ctes = self._with(node, {}, None)
        scope = Scope()
        target = self._target(node.this, scope)
        self._from(node, scope, ctes, None)
        for e in node.expressions:
            self._assign(e, target, scope, ctes)
        self._rest(node, scope, ctes, {"with_", "this", "from_", "joins", "laterals", "expressions"})

    def _delete(self, node: exp.Delete) -> None:
        ctes = self._with(node, {}, None)
        scope = Scope()
        self._target(node.this, scope)
        for item in node.args.get("using") or []:
            self._source(item, scope, ctes, None)
        self._rest(node, scope, ctes, {"with_", "this", "using"})

    def _merge(self, node: exp.Merge) -> None:
        ctes = self._with(node, {}, None)
        scope = Scope()
        target = self._target(node.this, scope)
        self._source(node.args["using"], scope, ctes, None)
        for when in node.args["whens"].expressions:
            then = when.args.get("then")
            if isinstance(then, exp.Update):
                for e in then.expressions:
                    self._assign(e, target, scope, ctes)
            elif isinstance(then, exp.Insert):
                cols, cells = then.this, then.expression
                if not isinstance(cols, exp.Tuple) or not isinstance(cells, exp.Tuple):
                    raise UnsupportedSQLError("MERGE INSERT needs an explicit column list and values")
                for c, cell in zip(cols.expressions, cells.expressions, strict=True):
                    out = self._target_column(c.this if isinstance(c, exp.Column) else c, target)
                    self._write(out, self.expr(cell, scope, ctes, self._values_of(out)))
            if when.args.get("condition"):
                self.expr(when.args["condition"], scope, ctes)
        self._rest(node, scope, ctes, {"with_", "this", "using", "whens"})

    def _create(self, node: exp.Create) -> None:
        if not isinstance(node.expression, exp.Query) or not isinstance(node.this, exp.Table):
            raise UnsupportedSQLError("only CREATE TABLE/VIEW ... AS SELECT is supported")
        target = self._target(node.this, Scope())
        for o in self.query(node.expression, {}, None):
            out = target.columns.get(o.src.lower())
            if out is None:
                raise UnknownIdentifierError(
                    f"column {o.src or '<unnamed>'!r} is not declared in the created table"
                )
            if out.dst.lower() != o.dst.lower():
                raise CollisionError(f"column {o.src!r}: alias it so that it matches the created table")
            self._write(out, o.origins)

    def _rest(self, node: exp.Expr, scope: Scope, ctes: Ctes, skip: set[str]) -> None:
        for key, value in node.args.items():
            if key in skip:
                continue
            for child in value if isinstance(value, list) else [value]:
                if isinstance(child, exp.Expr):
                    self.expr(child, scope, ctes)

    # ---- queries -------------------------------------------------------------------------------
    def _with(self, node: exp.Expr, ctes: Ctes, outer: Scope | None) -> Ctes:
        with_ = node.args.get("with_")
        if not with_:
            return ctes
        ctes = dict(ctes)
        for cte in with_.expressions:
            alias = cte.args["alias"]
            src, dst = self._alias(alias.this)
            columns = [self._alias(c) for c in alias.args.get("columns") or []]
            body = cte.this
            if with_.args.get("recursive") and isinstance(body, exp.SetOperation):
                inner = self._with(body, ctes, outer)
                first = self.query(body.this, inner, outer)
                seed = self._renamed(first, columns)
                second = self.query(body.expression, inner | {src.lower(): (dst, seed)}, outer)
                outs = self._renamed(self._union(first, second), columns)
                self._rest(
                    body, Scope(outer, aliases=_as_columns(outs)), inner, {"with_", "this", "expression"}
                )
            else:
                outs = self._renamed(self.query(body, ctes, outer), columns)
            ctes[src.lower()] = (dst, outs)
        return ctes

    @staticmethod
    def _renamed(outs: list[Out], names: list[tuple[str, str]]) -> list[Out]:
        if not names:
            return outs
        if len(names) != len(outs):
            raise UnsupportedSQLError("the alias column list does not match the projection size")
        return [Out(s, d, o.origins, o.direct) for (s, d), o in zip(names, outs, strict=True)]

    @staticmethod
    def _union(left: list[Out], right: list[Out]) -> list[Out]:
        if len(left) != len(right):
            raise UnsupportedSQLError("set operation branches have different projection sizes")
        return [
            Out(a.src, a.dst, a.origins | b.origins, a.direct if a.direct == b.direct else None)
            for a, b in zip(left, right, strict=True)
        ]

    def query(self, node: exp.Expr, ctes: Ctes, outer: Scope | None) -> list[Out]:
        ctes = self._with(node, ctes, outer)
        if isinstance(node, exp.Select):
            return self._select(node, ctes, outer)
        if isinstance(node, exp.SetOperation):
            if node.args.get("by_name"):
                raise UnsupportedSQLError("set operations BY NAME are not supported")
            outs = self._union(self.query(node.this, ctes, outer), self.query(node.expression, ctes, outer))
            skip = {"with_", "this", "expression"}
        elif isinstance(node, exp.Subquery):
            outs = self.query(node.this, ctes, outer)
            skip = {"with_", "this", "alias"}
        else:
            raise UnsupportedSQLError(f"query form {node.key.upper()} is not supported")
        self._rest(node, Scope(outer, aliases=_as_columns(outs)), ctes, skip)
        return outs

    def _from(self, node: exp.Expr, scope: Scope, ctes: Ctes, outer: Scope | None) -> None:
        if node.args.get("from_"):
            self._source(node.args["from_"].this, scope, ctes, outer)
        self._joins(node, scope, ctes, outer)
        for lateral in node.args.get("laterals") or []:
            self._source(lateral, scope, ctes, outer)

    def _joins(self, node: exp.Expr, scope: Scope, ctes: Ctes, outer: Scope | None) -> None:
        for join in node.args.get("joins") or []:
            if join.args.get("method"):
                raise UnsupportedSQLError(f"{join.args['method']} JOIN is not supported, use ON")
            before = list(scope.sources.values())
            self._source(join.this, scope, ctes, outer)
            added = list(scope.sources.values())[len(before) :]
            if join.args.get("on"):
                self.expr(join.args["on"], scope, ctes)
            for item in join.args.get("using") or []:
                ident = item.this if isinstance(item, exp.Column) else item
                low = ident.name.lower()
                found = [[s.columns[low] for s in side if low in s.columns] for side in (before, added)]
                if not found[0] or not found[1]:
                    raise UnknownIdentifierError(
                        f"USING column {ident.name!r} is missing on one side of the join"
                    )
                targets = {o.dst.lower() for side in found for o in side}
                if len(targets) > 1:
                    raise CollisionError(
                        f"USING({ident.name}): both sides translate differently, use ON instead"
                    )
                scope.merged.add(low)
                self._rename(ident, found[0][0].dst)

    def _source(self, node: exp.Expr, scope: Scope, ctes: Ctes, outer: Scope | None) -> None:
        if node.args.get("pivots") or node.args.get("match_recognize"):
            raise UnsupportedSQLError("PIVOT, UNPIVOT and MATCH_RECOGNIZE are not supported")
        alias = node.args.get("alias")
        alias_ident = alias.this if isinstance(alias, exp.TableAlias) else None
        alias_columns = (alias.args.get("columns") or []) if isinstance(alias, exp.TableAlias) else []

        if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
            src, source = self._table(node, ctes)
            if alias_columns:
                raise UnsupportedSQLError("column lists on table aliases are not supported")
            if alias_ident:
                src, source.label = self._alias(alias_ident)
                source.db = None
            scope.add(src, source)
        elif isinstance(node, exp.Subquery) and isinstance(node.this, exp.Table):
            if alias_ident:
                raise UnsupportedSQLError("aliases on parenthesised joins are not supported")
            self._source(node.this, scope, ctes, outer)
        elif isinstance(node, (exp.Subquery, exp.Lateral)) and isinstance(node.this, exp.Query):
            lateral = isinstance(node, exp.Lateral)
            inner = node.this
            outs = self.query(inner, ctes, scope if lateral else outer)
            outs = self._renamed(outs, [self._alias(c) for c in alias_columns])
            src, dst = self._alias(alias_ident) if alias_ident else (f"<subquery {len(scope.sources)}>",) * 2
            scope.add(src, Source(dst, _as_columns(outs)))
        elif isinstance(node, (exp.Values, exp.Unnest, exp.Table, exp.Lateral)):
            # Row generators: the only visible names are the ones given by the alias.
            origins = frozenset().union(
                *(
                    self.expr(c, scope, ctes)
                    for k, v in node.args.items()
                    if k not in ("alias", "joins")
                    for c in (v if isinstance(v, list) else [v])
                    if isinstance(c, exp.Expr)
                )
            )
            names = [self._alias(c) for c in alias_columns]
            src, dst = self._alias(alias_ident) if alias_ident else (f"<rows {len(scope.sources)}>",) * 2
            if not names and alias_ident:
                names = [(src, dst)]
            scope.add(src, Source(dst, _as_columns(Out(s, d, origins) for s, d in names)))
        else:
            raise UnsupportedSQLError(f"source {node.key.upper()} is not supported")
        self._joins(node, scope, ctes, outer)

    def _table(self, node: exp.Table, ctes: Ctes) -> tuple[str, Source]:
        name, db = node.name, node.args.get("db")
        if node.args.get("catalog"):
            raise UnsupportedSQLError("catalog-qualified tables are not supported")
        if not db and name.lower() in ctes:
            dst, outs = ctes[name.lower()]
            self._rename(node.this, dst)
            return name, Source(dst, _as_columns(outs))
        if db:
            key = self.by_schema.get((db.name.lower(), name.lower()))
            if key is None:
                close = _hint(f"{db.name}.{name}".lower(), [f"{s}.{t}" for s, t in self.by_schema])
                raise UnknownIdentifierError(f"table {db.name}.{name} is not declared in the mapping" + close)
        else:
            keys = self.by_name.get(name.lower(), [])
            if not keys:
                raise UnknownIdentifierError(
                    f"table {name!r} is not declared in the mapping" + _hint(name.lower(), self.by_name)
                )
            if len(keys) > 1:
                raise AmbiguousIdentifierError(f"table {name!r} exists in several schemas, qualify it")
            key = keys[0]
        schema, table = self.config.tables[key]
        dst_schema, dst = (schema.fake, table.fake) if self.forward else (schema.real, table.real)
        pair = None
        if db:
            pair = (db.name.lower(), dst_schema)
            self._rename(db, dst_schema)
        elif self.dst_count[dst.lower()] > 1:
            node.set("db", self._new_ident(dst_schema))
        self._rename(node.this, dst)
        self.info.reads.add(key)
        columns = {}
        for c in table.columns:
            src_c, dst_c = (c.real, c.fake) if self.forward else (c.fake, c.real)
            ref = (*key, c.real.lower())
            columns[src_c.lower()] = Out(src_c, dst_c, frozenset({ref}), ref)
        return name, Source(dst, columns, key, pair)

    def _select(self, node: exp.Select, ctes: Ctes, outer: Scope | None) -> list[Out]:
        scope = Scope(outer)
        self._from(node, scope, ctes, outer)
        outs: list[Out] = []
        for i, projection in enumerate(list(node.expressions)):
            if isinstance(projection, exp.Star) or (
                isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
            ):
                outs += self._star(projection, scope)
                continue
            if isinstance(projection, exp.Alias):
                inner = projection.this
                origins = self.expr(inner, scope, ctes)
                src, dst = self._alias(projection.args["alias"])
                out = Out(src, dst, origins, self._direct(inner))
                scope.aliases.setdefault(src.lower(), out)
            elif isinstance(projection, exp.Column):
                src = projection.name
                found = self._column(projection, scope)
                out = Out(src, projection.name, found.origins, found.direct)
                if any(o.dst.lower() == out.dst.lower() and o.src.lower() != src.lower() for o in outs):
                    # Distinct names became identical: an alias keeps the output columns distinct.
                    out.dst = self.names.alias(src)
                    aliased = exp.Alias(this=projection.copy(), alias=self._new_ident(out.dst))
                    self.done.update(id(n) for n in aliased.find_all(exp.Identifier))
                    self.detached.append(projection)
                    node.expressions[i].replace(aliased)
            else:
                out = Out("", "", self.expr(projection, scope, ctes))
            outs.append(out)
        skip = {"with_", "from_", "joins", "laterals", "expressions", "order"}
        self._rest(node, scope, ctes, skip)
        if node.args.get("order"):
            self.expr(node.args["order"], scope, ctes, alias_first=True)
        return outs

    def _star(self, node: exp.Expr, scope: Scope) -> list[Out]:
        star = node.this if isinstance(node, exp.Column) else node
        if star.args.get("replace") or star.args.get("rename"):
            raise UnsupportedSQLError("SELECT * REPLACE/RENAME is not supported")
        if isinstance(node, exp.Column):
            ident = node.args["table"]
            source = scope.sources.get(ident.name.lower())
            if source is None:
                raise UnknownIdentifierError(f"source {ident.name!r} is unknown in this scope")
            self._rename(ident, source.label)
            if node.args.get("db"):
                self._schema(node, source)
            sources = [source]
        else:
            sources = list(scope.sources.values())
        outs, merged = [], set()
        for source in sources:
            for low, o in source.columns.items():
                if low in scope.merged and len(sources) > 1:
                    if low in merged:
                        continue
                    merged.add(low)
                outs.append(o)
        for item in star.args.get("except_") or []:
            ident = item.this if isinstance(item, exp.Column) else item
            hits = [o for o in outs if o.src.lower() == ident.name.lower()]
            if not hits:
                raise UnknownIdentifierError(f"column {ident.name!r} in the star exclusion is unknown")
            targets = {o.dst.lower() for o in hits}
            if len(targets) > 1 or any(o.dst.lower() in targets and o not in hits for o in outs):
                raise CollisionError(f"star exclusion of {ident.name!r} is ambiguous after translation")
            self._rename(ident, hits[0].dst)
            outs = [o for o in outs if o not in hits]
        return outs

    # ---- expressions ---------------------------------------------------------------------------
    def _direct(self, node: exp.Expr) -> ColumnKey | None:
        out = self.resolved.get(id(node))
        return out.direct if out else None

    def _values_of(self, out: Out | None) -> dict[str, str] | None:
        if out is None or out.direct is None:
            return None
        s, t, c = out.direct
        column = self.config.tables[(s, t)][1].column(c)
        return column.values if column else None

    def expr(
        self,
        node: exp.Expr,
        scope: Scope,
        ctes: Ctes,
        values: dict[str, str] | None = None,
        alias_first: bool = False,
    ) -> frozenset[ColumnKey]:
        """Translate an expression and return the base columns it reads.

        Steps, in order: leaves (queries, columns, literals, placeholders) end here; JSON accessors are
        unfolded into one form; constructs that can hide names are refused; function names are translated;
        then the children are translated in turn.
        """
        for types, leaf in self._LEAVES:
            if isinstance(node, types):
                done = leaf(self, node, scope, ctes, values, alias_first)
                if done is not None:
                    return done
        node = self._unfold_json(node)
        if isinstance(node, JSON_EXTRACTS) and isinstance(node.args.get(_json_arg(node)), exp.JSONPath):
            return self._json(node, scope, ctes, alias_first)[0]
        _refuse(node)
        if _is_json_call(node):
            return self._json_call(node, scope, ctes, alias_first)
        self._rename_calls(node)
        return self._children(node, scope, ctes, alias_first)

    def _query_leaf(self, node: exp.Expr, scope: Scope, ctes: Ctes, *_: Any) -> frozenset[ColumnKey]:
        outs = self.query(node, ctes, scope)
        return frozenset().union(*(o.origins for o in outs))

    def _column_leaf(
        self, node: exp.Column, scope: Scope, ctes: Ctes, values: Any, alias_first: bool
    ) -> frozenset[ColumnKey]:
        return self._column(node, scope, alias_first).origins

    def _literal_leaf(
        self, node: exp.Literal, scope: Scope, ctes: Ctes, values: dict[str, str] | None, *_: Any
    ) -> frozenset[ColumnKey]:
        if not node.is_string:
            if self._compared(node):
                node.set("this", self.names.number(node.this))
            return NO_ORIGIN
        role = "unit" if isinstance(node.parent, exp.Interval) else TECHNICAL.get(node.arg_key or "")
        if role:
            self.names.technical(node.this, role)
        else:
            node.set("this", self.names.literal(node.this, values))
        return NO_ORIGIN

    def _placeholder_leaf(self, node: exp.Placeholder, *_: Any) -> frozenset[ColumnKey] | None:
        if isinstance(node.this, exp.Identifier):
            self._alias(node.this)  # %(name)s
            return NO_ORIGIN
        if isinstance(node.this, str) and node.this:
            node.set("this", self.names.alias(node.this))
            return NO_ORIGIN
        return None  # bare ? or %s: nothing to translate

    #: Leaf handlers, tried in order; a handler returning None lets the node go on to the next steps.
    _LEAVES: tuple[tuple[type | tuple[type, ...], Callable[..., frozenset[ColumnKey] | None]], ...] = (
        (exp.Query, _query_leaf),
        (exp.Column, _column_leaf),
        (exp.Literal, _literal_leaf),
        (exp.Placeholder, _placeholder_leaf),
    )

    def _unfold_json(self, node: exp.Expr) -> exp.Expr:
        """`->`/`->>` chains and jsonb_extract_path(_text) calls become one JSON accessor with a path."""
        if isinstance(node, (exp.JSONBExtract, exp.JSONBExtractScalar)):
            return self._json_chain(node)
        if isinstance(node, exp.Anonymous) and node.name.upper() in JSONB_PATH_CALLS:
            # jsonb_extract_path(_text)(col, 'a', 'b') is col #> / #>> '{a,b}'.
            base, *rest = node.expressions or [None]
            if base is None or not rest or not all(isinstance(k, exp.Literal) and k.is_string for k in rest):
                raise UnsupportedSQLError("jsonb_extract_path needs constant keys")
            return self._chain(node, base, [k.this for k in rest], node.name.upper().endswith("_TEXT"))
        return node

    def _rename_calls(self, node: exp.Expr) -> None:
        """Declared functions get their real or fake name; window names are aliases."""
        if isinstance(node, (exp.Anonymous, exp.AnonymousAggFunc)):
            name = node.name
            if name.lower() in self.functions:
                node.set("this", self.functions[name.lower()])
            elif name.upper() not in self.builtins:
                known = [*self.functions, *(b.lower() for b in self.builtins)]
                raise UnknownIdentifierError(
                    f"function {name!r} is not declared under `functions`" + _hint(name.lower(), known)
                )
        if isinstance(node, exp.Window):
            for key in ("this", "alias"):
                if isinstance(node.args.get(key), exp.Identifier):
                    self._alias(node.args[key])

    def _children(self, node: exp.Expr, scope: Scope, ctes: Ctes, alias_first: bool) -> frozenset[ColumnKey]:
        """Translate the children; literals compared with a column take that column's mapped values."""
        hint = None
        if isinstance(node, COMPARISONS) or (isinstance(node, exp.Case) and node.this):
            for child in (node.this, node.args.get("expression")):
                if isinstance(child, exp.Column):
                    hint = hint or self._values_of(self._column(child, scope, alias_first))
        origins: set[ColumnKey] = set()
        for child in list(node.iter_expressions()):
            if isinstance(child, exp.Identifier):
                continue  # already translated above, or reported by the final check
            if isinstance(child, exp.Column) and id(child) in self.resolved:
                origins |= self.resolved[id(child)].origins
            elif (
                isinstance(node, exp.Case)
                and isinstance(child, exp.If)
                and isinstance(child.this, exp.Literal)
            ):
                self.expr(child.this, scope, ctes, hint)
                origins |= self.expr(child.args["true"], scope, ctes, None, alias_first)
            else:
                origins |= self.expr(child, scope, ctes, hint, alias_first)
        return frozenset(origins)

    def _json(
        self, node: exp.Expr, scope: Scope, ctes: Ctes, alias_first: bool
    ) -> tuple[frozenset[ColumnKey], dict[tuple[str, ...], tuple[str, ...]], tuple[str, ...]]:
        """Translate the keys of a JSON path through the `keys` of the JSON column it reads."""
        origins, keys, prefix = self._json_base(node.this, scope, ctes, alias_first)
        path = node.args[_json_arg(node)]
        if not isinstance(node, exp.JSONValue) and len(path.expressions) == 2:
            # One key: rendered as -> / ->> on every side, not as a function. Never with more keys:
            # PostgreSQL would get `->> 'a' ->> 'b'`, which applies the second step to text.
            node.set("only_json_types", True)
        prefix = self._json_path(node.args[_json_arg(node)], keys, prefix)
        for key, child in node.args.items():
            if key not in ("this", _json_arg(node)) and isinstance(child, exp.Expr):
                origins |= self.expr(child, scope, ctes, None, alias_first)
        return origins, keys, prefix

    def _json_chain(self, node: exp.Expr) -> exp.Expr:
        """PostgreSQL `col #>> '{a,b}'` is exactly `col->'a'->>'b'`: rewritten as such, then translated."""
        path = node.expression
        if not (isinstance(path, exp.Literal) and path.is_string):
            raise UnsupportedSQLError("a #> path must be a constant")
        text = path.this.strip()
        keys = (
            [k.strip() for k in text[1:-1].split(",")] if text.startswith("{") and text.endswith("}") else []
        )
        if any(ch in k for k in keys for ch in '"{}\\'):
            raise UnsupportedSQLError("this #> path is not supported, write it with -> and ->>")
        return self._chain(node, node.this, keys, isinstance(node, exp.JSONBExtractScalar))

    def _chain(self, node: exp.Expr, base: exp.Expr, keys: list[str], scalar: bool) -> exp.Expr:
        if not keys or any(not k or k.isdigit() for k in keys):
            # Numbers are array indexes or keys, depending on the value: no single chain says the same.
            raise UnsupportedSQLError("this JSON path is not supported, write it with -> and ->>")
        chain = base
        for i, key in enumerate(keys):
            kind = exp.JSONExtractScalar if scalar and i == len(keys) - 1 else exp.JSONExtract
            jpath = exp.JSONPath(expressions=[exp.JSONPathRoot(), exp.JSONPathKey(this=key)])
            chain = kind(this=chain, expression=jpath, only_json_types=True)
        node.replace(chain)
        self.detached.append(node)
        self.reshaped = True
        return chain

    def _json_call(self, node: exp.Anonymous, scope: Scope, ctes: Ctes, alias_first: bool) -> frozenset:
        """JSON_VALUE(col, '$.a.b') read back as a plain function call: its path is a string."""
        base, path, *rest = node.expressions
        origins, keys, prefix = self._json_base(base, scope, ctes, alias_first)
        try:
            parsed = jsonpath.parse(path.this)
        except SqlglotError:
            raise UnsupportedSQLError("a JSON path cannot be read") from None
        self._json_path(parsed, keys, prefix)
        path.set("this", parsed.sql(MOCK_DIALECT)[1:-1].replace("''", "'"))
        for child in rest:
            origins |= self.expr(child, scope, ctes, None, alias_first)
        return origins

    def _json_base(
        self, base: exp.Expr, scope: Scope, ctes: Ctes, alias_first: bool
    ) -> tuple[frozenset[ColumnKey], dict[tuple[str, ...], tuple[str, ...]], tuple[str, ...]]:
        if self.config.real_dialect in JSON_REFUSED:
            # sqlglot writes their paths in forms it cannot read back (`JSON_VALUE(...) ->> '$'`).
            raise UnsupportedSQLError(f"JSON paths are not supported on {self.config.real_dialect}")
        while isinstance(base, exp.Paren):
            base = base.this
        if isinstance(base, JSON_EXTRACTS) and isinstance(base.args.get(_json_arg(base)), exp.JSONPath):
            return self._json(base, scope, ctes, alias_first)
        if not isinstance(base, exp.Column):
            raise UnsupportedSQLError("a JSON path must start from a JSON column")
        out = self._column(base, scope, alias_first)
        column = None
        if out.direct:
            s, t, c = out.direct
            column = self.config.tables[(s, t)][1].column(c)
        if column is None or not column.keys:
            raise UnknownIdentifierError("a JSON path must read a JSON column with declared `keys`")
        return out.origins, column.key_paths(self.forward), ()

    @staticmethod
    def _json_path(
        path: exp.Expr, keys: dict[tuple[str, ...], tuple[str, ...]], prefix: tuple[str, ...]
    ) -> tuple[str, ...]:
        for part in path.expressions:
            if isinstance(part, exp.JSONPathRoot):
                continue
            if isinstance(part, exp.JSONPathSubscript) and isinstance(part.this, int):
                continue  # array index: keys are looked up without it
            if not (isinstance(part, exp.JSONPathKey) and isinstance(part.this, str)):
                raise UnsupportedSQLError(f"JSON path part {part.key} is not supported")
            prefix = (*prefix, part.this)
            if prefix not in keys:
                siblings = [k[-1] for k in keys if k[:-1] == prefix[:-1]]
                raise UnknownIdentifierError(
                    "a JSON key is not declared under `keys` of its column"
                    + _hint(prefix[-1].lower(), siblings)
                )
            part.set("this", keys[prefix][-1])
        return prefix

    def _compared(self, node: exp.Expr) -> bool:
        """Is this literal a data value (filter operand, inserted value, CASE result)?"""
        child, parent = node, node.parent
        while isinstance(parent, (exp.Paren, exp.Neg, exp.Cast)):
            child, parent = parent, parent.parent
        if isinstance(parent, (*COMPARISONS, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.Tuple)):
            return not isinstance(parent, exp.Tuple) or isinstance(parent.parent, exp.Values)
        if isinstance(parent, exp.If):
            return child.arg_key == "true"
        if isinstance(parent, exp.Case):
            return child.arg_key == "default"
        return False

    def _schema(self, node: exp.Expr, source: Source) -> None:
        db = node.args["db"]
        if node.args.get("catalog") or source.db is None or db.name.lower() != source.db[0]:
            raise UnknownIdentifierError(f"qualifier {db.name!r} does not match a source of this scope")
        self._rename(db, source.db[1])

    def _column(self, node: exp.Column, scope: Scope, alias_first: bool = False) -> Out:
        out = self._resolve(node, scope, alias_first)
        self.resolved[id(node)] = out
        return out

    def _resolve(self, node: exp.Column, scope: Scope, alias_first: bool) -> Out:
        name, low, qualifier = node.name, node.name.lower(), node.args.get("table")
        inner: list[Scope] = []
        current: Scope | None = scope
        while current:
            if qualifier:
                source = current.sources.get(qualifier.name.lower())
                if source:
                    out = source.columns.get(low)
                    if out is None:
                        raise UnknownIdentifierError(
                            f"column {qualifier.name}.{name} is not declared" + _hint(low, source.columns)
                        )
                    if any(
                        s.label.lower() == source.label.lower() for i in inner for s in i.sources.values()
                    ):
                        raise CollisionError(
                            f"source {qualifier.name!r} is shadowed after translation, alias it"
                        )
                    if node.args.get("db"):
                        self._schema(node, source)
                    self._rename(qualifier, source.label)
                    return self._use(node, out)
            else:
                if alias_first and current is scope and low in current.aliases:
                    return self._use(node, current.aliases[low])
                hits = [s for s in current.sources.values() if low in s.columns]
                if len(hits) > 1 and low not in current.merged:
                    raise AmbiguousIdentifierError(f"column {name!r} exists in several sources, qualify it")
                if hits:
                    out = self._use(node, hits[0].columns[low])
                    others = [s for c in (*inner, current) for s in c.sources.values() if s not in hits]
                    dst = out.dst.lower()
                    if any(o.dst.lower() == dst for s in others for o in s.columns.values()):
                        if hits[0].label.startswith("<"):
                            raise CollisionError(
                                f"column {name!r} is ambiguous after translation, alias its source"
                            )
                        node.set("table", self._new_ident(hits[0].label))
                    return out
                if low in current.aliases:
                    return self._use(node, current.aliases[low])
            inner.append(current)
            current = current.outer
        if qualifier:
            raise UnknownIdentifierError(f"source {qualifier.name!r} is unknown in this scope")
        seen: list[str] = []
        current = scope
        while current:
            seen += [c for s in current.sources.values() for c in s.columns]
            current = current.outer
        raise UnknownIdentifierError(
            f"column {name!r} is not declared in any source of this scope" + _hint(low, seen)
        )

    def _use(self, node: exp.Column, out: Out) -> Out:
        if out.ambiguous:
            raise AmbiguousIdentifierError(f"column {node.name!r} is produced twice by a subquery, alias it")
        if out.conflict:
            raise CollisionError(
                f"column {node.name!r} is ambiguous after translation, alias it in the subquery"
            )
        self._rename(node.this, out.dst)
        return out


#: Constructs refused because they can hide names from the resolver, with the reason given to the user.
REFUSED: tuple[tuple[tuple[type, ...], str], ...] = (
    ((exp.JSONPath, exp.JSONPathPart, exp.Command, exp.Hint), "{} can hide names and is not supported"),
    (
        (exp.RawString, exp.National, exp.HexString, exp.ByteString, exp.UnicodeString),
        "prefixed string literals are not supported",
    ),
    ((exp.Parameter,), "@parameters are not supported, use :name"),
)


def _refuse(node: exp.Expr) -> None:
    for types, message in REFUSED:
        if isinstance(node, types):
            raise UnsupportedSQLError(message.format(node.key.upper()))
    if isinstance(node, exp.DataType) and node.this == exp.DataType.Type.USERDEFINED:
        raise UnsupportedSQLError("user-defined types are not supported")


def _is_json_call(node: exp.Expr) -> TypeGuard[exp.Anonymous]:
    """JSON_VALUE(col, '$.a') and the like: a JSON function with a constant path."""
    if not isinstance(node, exp.Anonymous) or node.name.upper() not in JSON_CALLS:
        return False
    if len(node.expressions) < 2:
        return False
    path = node.expressions[1]
    return isinstance(path, exp.Literal) and path.is_string and path.this.startswith("$")


def _hint(name: str, candidates) -> str:
    """A close name of the same side, if any: the caller's own vocabulary, never the other side's."""
    names = sorted({c for c in candidates if not c.startswith("<")})
    close = [c for c in names if name in c.split("_")] or difflib.get_close_matches(
        name, names, n=1, cutoff=0.6
    )
    return f"; did you mean {close[0]!r}?" if close else ""
