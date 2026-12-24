"""Table and column lineage from the mapping and from SQL, with minimal slicing."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from .config import ColumnKey, ShadowConfig, TableKey
from .errors import UnknownIdentifierError
from .resolver import _hint
from .rewriter import Rewriter

Level = Literal["upstream", "downstream", "both"]
Side = Literal["real", "fake"]
EdgeKind = Literal["fk", "flow"]
Node = tuple[str, ...]  # (schema, table), (schema, table, column), or ("query", name[, column])


@dataclass(frozen=True, order=True)
class Edge:
    """`source` feeds `target`."""

    source: Node
    target: Node
    kind: EdgeKind


@dataclass
class Slice:
    tables: set[TableKey]
    queries: set[str]
    edges: list[Edge]
    columns: set[ColumnKey] | None = None  # None: every column of the tables


@dataclass
class Lineage:
    """Graph in real names; rendering translates it to the requested side."""

    config: ShadowConfig
    rewriter: Rewriter
    table_edges: set[Edge] = field(default_factory=set)
    column_edges: set[Edge] = field(default_factory=set)

    @classmethod
    def build(
        cls,
        config: ShadowConfig,
        queries: Iterable[tuple[str, str] | tuple[str, str, str]] = (),
        rewriter: Rewriter | None = None,
    ) -> Lineage:
        """`queries` holds (name, real SQL) pairs, or (name, real SQL, dialect) triples."""
        graph = cls(config, rewriter or Rewriter(config))
        for key, (_, table) in config.tables.items():
            for c in table.columns:
                target = (*key, c.real.lower())
                links: list[tuple[str, EdgeKind]] = [(d, "flow") for d in c.derived_from]
                if c.references:
                    links.insert(0, (c.references, "fk"))
                for ref, kind in links:
                    source = config.lookup(ref)[0]
                    graph.column_edges.add(Edge(source, target, kind))
                    if source[:2] != key:
                        graph.table_edges.add(Edge(source[:2], key, kind))
        for name, sql, *dialect in queries:
            graph.add_sql(name, sql, dialect=dialect[0] if dialect else None)
        return graph

    def add_sql(self, name: str, sql: str, side: Side = "real", dialect: str | None = None) -> None:
        for statement in self.rewriter.using(dialect).analyze(sql, side):
            if statement.target:
                for read in statement.reads - {statement.target}:
                    self.table_edges.add(Edge(read, statement.target, "flow"))
                for target, origins in statement.writes:
                    self.column_edges |= {Edge(o, target, "flow") for o in origins if o != target}
                continue
            for read in statement.reads:
                self.table_edges.add(Edge(read, ("query", name), "flow"))
            for out in statement.outputs:
                label = out.src or "<expression>"
                self.column_edges |= {Edge(o, ("query", name, label), "flow") for o in out.origins}

    # ---- slicing -------------------------------------------------------------------------------
    def _find(self, ref: str, side: Side) -> Node:
        """Resolve `table`, `schema.table`, `table.column` or `schema.table.column`."""
        parts = tuple(ref.lower().split("."))
        hits: set[Node] = set()
        for key, (s, t) in self.config.tables.items():
            schema, table = getattr(s, side).lower(), getattr(t, side).lower()
            if parts in ((table,), (schema, table)):
                hits.add(key)
            for c in t.columns:
                column = getattr(c, side).lower()
                if parts in ((table, column), (schema, table, column)):
                    hits.add((*key, c.real.lower()))
        if len(hits) != 1:
            names = []  # same side only: an agent never learns a real name, nor that it typed one
            for s, t in self.config.tables.values():
                schema, table = getattr(s, side), getattr(t, side)
                names += [f"{schema}.{table}", *(f"{schema}.{table}.{getattr(c, side)}" for c in t.columns)]
            hint = "" if hits else _hint(ref.lower(), [n.lower() for n in names])
            raise UnknownIdentifierError(
                f"{ref!r} {'is ambiguous, qualify it' if hits else 'is not in the mapping'}{hint}"
            )
        return hits.pop()

    @staticmethod
    def _reach(start: Node, edges: set[Edge], depth: int, direction: Level) -> set[Node]:
        up: dict[Node, set[Node]] = defaultdict(set)
        down: dict[Node, set[Node]] = defaultdict(set)
        for e in edges:
            up[e.target].add(e.source)
            down[e.source].add(e.target)

        def walk(graphs: Sequence[Mapping[Node, set[Node]]]) -> set[Node]:
            seen, queue = {start}, deque([(start, 0)])
            while queue:
                node, d = queue.popleft()
                if d == depth:
                    continue
                for nxt in sorted(set().union(*(g[node] for g in graphs)) - seen):
                    seen.add(nxt)
                    queue.append((nxt, d + 1))
            return seen

        return walk({"upstream": [up], "downstream": [down], "both": [up, down]}[direction])

    def slice(self, ref: str, depth: int = 1, direction: Level = "both", side: Side = "fake") -> Slice:
        """Neighbourhood of a table or of a column, at most `depth` edges away."""
        start = self._find(ref, side)
        is_column = len(start) == 3
        edges = self.column_edges if is_column else self.table_edges
        nodes = self._reach(start, edges, depth, direction)
        kept = sorted(e for e in edges if e.source in nodes and e.target in nodes)
        queries = {n[1] for n in nodes if n[0] == "query" and n[:2] not in self.config.tables}
        real: set[ColumnKey] = {n for n in nodes if n[:2] in self.config.tables}  # pyright: ignore[reportAssignmentType]
        return Slice({(n[0], n[1]) for n in real}, queries, kept, real if is_column else None)

    # ---- rendering -----------------------------------------------------------------------------
    def _label(self, node: Node, side: Side) -> str:
        entry = self.config.tables.get((node[0], node[1]))
        if entry is None:
            names = (
                node[1:]
                if side == "real"
                else [n if n == "<expression>" else self.rewriter.file_name(n) for n in node[1:]]
            )
            return "query:" + ".".join(names)
        parts = [getattr(entry[0], side), getattr(entry[1], side)]
        if len(node) == 3:
            parts.append(getattr(entry[1].column(node[2]), side))
        return ".".join(parts)

    def to_dict(self, part: Slice, side: Side = "fake") -> dict:
        tables = []
        for key, (_, t) in self.config.tables.items():
            if key not in part.tables:
                continue
            columns = []
            for c in t.columns:
                ref = (*key, c.real.lower())
                if part.columns is not None and ref not in part.columns and not c.primary_key:
                    continue
                item = {"name": getattr(c, side), "type": c.type, "nullable": c.nullable}
                if c.primary_key:
                    item["primary_key"] = True
                if c.references:
                    target = self.config.lookup(c.references)[0]
                    if target[:2] in part.tables:
                        item["references"] = self._label(target, side)
                columns.append(item)
            tables.append({"table": self._label(key, side), "columns": columns})
        edges = [
            {"source": self._label(e.source, side), "target": self._label(e.target, side), "kind": e.kind}
            for e in part.edges
        ]
        queries = sorted(self._label(("query", q), side) for q in part.queries)
        return {"tables": tables, "queries": queries, "edges": edges}

    def to_mermaid(self, part: Slice, side: Side = "fake") -> str:
        data = self.to_dict(part, side)
        names = [t["table"] for t in data["tables"]] + data["queries"]
        names += [e[k] for e in data["edges"] for k in ("source", "target")]
        ids = {n: f"n{i}" for i, n in enumerate(dict.fromkeys(names))}
        lines = ["graph LR"] + [f'  {i}["{n}"]' for n, i in ids.items()]
        lines += [f"  {ids[e['source']]} -->|{e['kind']}| {ids[e['target']]}" for e in data["edges"]]
        return "\n".join(lines) + "\n"
