"""Deterministic synthetic data in DuckDB. Only fake names and mock values are used here."""

from __future__ import annotations

import json
import random
import re
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from .config import MONGODB, Column, ShadowConfig, Table, TableKey
from .errors import SynthesisError

MAX_TRIES = 200
CHUNK = 25_000  # rows per INSERT


def creation_order(config: ShadowConfig) -> list[TableKey]:
    """Parents before children. Cycles were rejected when the config was loaded."""
    order: list[TableKey] = []

    def visit(key: TableKey) -> None:
        if key in order:
            return
        for c in config.tables[key][1].columns:
            if c.references:
                parent = config.lookup(c.references)[0][:2]
                if parent != key:
                    visit(parent)
        order.append(key)

    for key in config.tables:
        visit(key)
    return order


def schema_ddl(config: ShadowConfig) -> str:
    """DDL of the mock database, safe to show to the agent."""
    out = [f"CREATE SCHEMA IF NOT EXISTS {s.fake};" for s in config.schemas]
    for key in creation_order(config):
        schema, table = config.tables[key]
        lines = []
        for c in table.columns:
            extra = "" if c.nullable or c.primary_key else " NOT NULL"
            extra += " UNIQUE" if c.unique and not c.primary_key else ""
            lines.append(f"{c.fake} {c.type}{extra}")
        if table.key:
            lines.append(f"PRIMARY KEY ({', '.join(c.fake for c in table.key)})")
        notes = []
        for c in table.columns:
            if not c.references:
                continue
            (ps, pt, _), parent = config.lookup(c.references)
            p_schema, p_table = config.tables[(ps, pt)]
            if p_schema is schema and p_table is not table:
                lines.append(
                    f"FOREIGN KEY ({c.fake}) REFERENCES {p_schema.fake}.{p_table.fake} ({parent.fake})"
                )
            else:
                # DuckDB rejects cross-schema keys, and self-references inside one INSERT.
                # The contracts check both.
                notes.append(f"-- {c.fake} references {p_schema.fake}.{p_table.fake}.{parent.fake}")
        body = ",\n  ".join(lines)
        out.append("\n".join([*notes, f"CREATE TABLE {schema.fake}.{table.fake} (\n  {body}\n);"]))
    return "\n\n".join(out) + "\n"


def _fill(pattern: str, rng: random.Random) -> str:
    table = {"#": "0123456789", "?": "abcdefghijklmnopqrstuvwxyz"}
    return "".join(rng.choice(table[ch]) if ch in table else ch for ch in pattern)


_DECIMAL = re.compile(r"(?:DECIMAL|NUMERIC|NUMBER)\s*\(\s*(\d+)\s*(?:,\s*(-?\d+)\s*)?\)", re.IGNORECASE)


def _decimal(type_: str) -> tuple[float, int] | None:
    """Largest absolute value and scale a DECIMAL(p, s) holds, or None for another type."""
    m = _DECIMAL.search(type_)
    if not m:
        return None
    precision, scale = int(m[1]), int(m[2] or 0)
    return 10.0 ** (precision - scale) - 10.0**-scale, max(scale, 0)


def _number(c: Column, rng: random.Random) -> float:
    s = c.synth
    low = c.min if c.min is not None else 0.0
    high = c.max if c.max is not None else max(low, 0.0) + 1000.0
    if bounds := _decimal(c.type):
        # The default range must fit the declared precision: DECIMAL(3,2) holds at most 9.99.
        low, high = max(low, -bounds[0]), min(high, bounds[0])
        high = max(high, low)
    if s.distribution == "normal":
        mean = s.mean if s.mean is not None else (low + high) / 2
        std = s.std if s.std is not None else (high - low) / 6
        return min(max(rng.gauss(mean, std), low), high)
    return rng.uniform(low, high)


def _value(c: Column, rng: random.Random, row: int) -> Any:
    s, family = c.synth, c.family
    if s.choices or c.values:
        return rng.choices(s.choices or list(c.values.values()), weights=s.weights)[0]
    if s.pattern is not None:
        return _fill(s.pattern, rng)
    if family == "int":
        if c.min is None and c.max is None and (c.primary_key or c.unique):
            return row + 1
        return round(_number(c, rng))
    if family == "float":
        bounds = _decimal(c.type)
        if bounds is None:
            return round(_number(c, rng), 2)
        limit, scale = bounds
        return max(min(round(_number(c, rng), scale), limit), -limit)  # rounding may cross the limit
    if family == "bool":
        return rng.random() < 0.5
    if family == "uuid":
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))
    if family in ("date", "timestamp"):
        try:
            start, end = datetime.fromisoformat(s.start), datetime.fromisoformat(s.end)
        except ValueError as e:
            raise SynthesisError(f"column {c.fake!r}: synth.start and synth.end must be ISO dates") from e
        if end < start:
            raise SynthesisError(f"column {c.fake!r}: synth.end is before synth.start")
        moment = start + timedelta(seconds=rng.randint(0, int((end - start).total_seconds())))
        return moment.date() if family == "date" else moment
    if family == "json":
        doc: dict[str, Any] = {}
        paths = list(c.keys.values())
        for path in paths:
            if any(other.startswith(path + ".") for other in paths):
                continue  # an object: its own keys fill it
            *parents, leaf = path.split(".")
            node = doc
            for p in parents:
                node = node.setdefault(p, {})
            node[leaf] = f"{leaf}_{rng.randint(1, 999):03d}"
        return json.dumps(doc)
    return f"{c.fake}_{row + 1:05d}" if c.primary_key or c.unique else f"{c.fake}_{rng.randint(1, 999):03d}"


def _rows(
    config: ShadowConfig, key: TableKey, parents: dict[tuple[str, ...], list[Any]]
) -> list[tuple[Any, ...]]:
    return _TableRows(config, key, parents).rows()


class _TableRows:
    """Mock rows of one table: unique columns, composite keys, foreign keys and self references hold."""

    def __init__(
        self, config: ShadowConfig, key: TableKey, parents: dict[tuple[str, ...], list[Any]]
    ) -> None:
        schema, self.table = config.tables[key]
        table = self.table
        self.where = f"{schema.fake}.{table.fake}"
        # One generator per column: adding a column does not change the others.
        self.rngs = {c.fake: random.Random(f"{config.seed}:{self.where}.{c.fake}") for c in table.columns}
        # Names, not Column objects: pydantic equality compares every field and dominated big tables.
        self.single = {c.fake for c in table.columns if table.is_unique(c)}
        self.composite = table.key if len(table.key) > 1 else []
        self.used: dict[str, set[Any]] = {name: set() for name in self.single}
        self.used_keys: set[tuple[Any, ...]] = set()
        self.pools: dict[str, list[Any]] = {}
        self.own: dict[str, str] = {}
        for c in table.columns:
            if c.references:
                self._link(config, key, c, parents)
        # Values already drawn for the parent column of each self reference, kept as rows are built.
        self.earlier: dict[str, list[Any]] = {parent: [] for parent in self.own.values()}

    def _link(
        self, config: ShadowConfig, key: TableKey, c: Column, parents: dict[tuple[str, ...], list[Any]]
    ) -> None:
        """The pool of parent values of a foreign key, or the parent column of a self reference."""
        assert c.references is not None
        ref, parent = config.lookup(c.references)
        if ref[:2] == key:
            self.own[c.fake] = parent.fake
            return
        pool = [v for v in parents[ref] if v is not None]
        if not pool and self.table.rows and not c.nullable:
            raise SynthesisError(
                f"{self.where}.{c.fake}: the parent table is empty but the column is not nullable"
            )
        if c.fake in self.single:
            pool = self.rngs[c.fake].sample(pool, len(pool))
            if len(pool) < self.table.rows and not c.nullable:
                raise SynthesisError(
                    f"{self.where}.{c.fake}: unique foreign key needs at least {self.table.rows} parent rows"
                )
        self.pools[c.fake] = pool

    def draw(self, c: Column, row: int) -> Any:
        rng = self.rngs[c.fake]
        if c.nullable and rng.random() < c.null_rate:
            return None
        if c.fake in self.own:
            # Earlier rows only: hierarchies stay acyclic and rows can be inserted in order.
            candidates = self.earlier[self.own[c.fake]]
            return rng.choice(candidates) if candidates else None
        if c.fake in self.pools:
            pool = self.pools[c.fake]
            if c.fake in self.single:
                return pool[row] if row < len(pool) else None
            return pool[int(len(pool) * rng.random() ** (1 + c.synth.skew))] if pool else None
        return _value(c, rng, row)

    def _unique_value(self, c: Column, row: int) -> Any:
        """A value, drawn again while a unique column already holds it."""
        for _ in range(MAX_TRIES):
            value = self.draw(c, row)
            if c.fake not in self.single or value is None or value not in self.used[c.fake]:
                break
        else:
            raise SynthesisError(
                f"{self.where}.{c.fake}: not enough distinct values for {self.table.rows} rows"
            )
        if c.fake in self.single and value is not None:
            self.used[c.fake].add(value)
        return value

    def _unique_key(self, record: dict[str, Any], row: int) -> None:
        """Draw the non-unique parts of a composite key again until the key is new."""
        for _ in range(MAX_TRIES):
            identity = tuple(record[c.fake] for c in self.composite)
            if identity not in self.used_keys:
                break
            for c in self.composite:
                if c.fake not in self.single:
                    record[c.fake] = self.draw(c, row)
        else:
            raise SynthesisError(f"{self.where}: not enough distinct primary keys for {self.table.rows} rows")
        self.used_keys.add(identity)

    def rows(self) -> list[tuple[Any, ...]]:
        out: list[tuple[Any, ...]] = []
        for i in range(self.table.rows):
            record = {c.fake: self._unique_value(c, i) for c in self.table.columns}
            if self.composite:
                self._unique_key(record, i)
            for parent, values in self.earlier.items():
                if record[parent] is not None:
                    values.append(record[parent])
            out.append(tuple(record.values()))
        return out


def populate(con: duckdb.DuckDBPyConnection, config: ShadowConfig) -> dict[str, int]:
    """Create and fill every table; returns row counts by fake table name."""
    con.execute(schema_ddl(config))
    parents: dict[tuple[str, ...], list[Any]] = {}
    counts = {}
    for key in creation_order(config):
        schema, table = config.tables[key]
        name = f"{schema.fake}.{table.fake}"
        rows = _rows(config, key, parents)
        # One statement per chunk, one list parameter per column: DuckDB binds a few lists instead of
        # one parameter per value, which dominated the build time.
        unnest = ", ".join(f"CAST(UNNEST(?) AS {c.type})" for c in table.columns)
        try:
            for i in range(0, len(rows), CHUNK):
                chunk = rows[i : i + CHUNK]
                con.execute(
                    f"INSERT INTO {name} SELECT {unnest}", [list(col) for col in zip(*chunk, strict=True)]
                )
        except duckdb.Error as e:
            raise SynthesisError(f"{name}: {e}") from e
        for i, c in enumerate(table.columns):
            if table.is_unique(c):
                parents[(*key, c.real.lower())] = [r[i] for r in rows]
        counts[name] = len(rows)
    return counts


def sql_part(config: ShadowConfig) -> ShadowConfig:
    """The mapping without its MongoDB collections."""
    return config.subset({k for k, (s, _) in config.tables.items() if s.dialect != MONGODB})


def _flat(config: ShadowConfig) -> ShadowConfig:
    """Nested fields become `a__b` columns so that DuckDB can synthesise them."""
    data = config.model_dump()
    for s in data["schemas"]:
        for t in s["tables"]:
            t["arrays"] = []
            for c in t["columns"]:
                c["real"], c["fake"] = c["real"].replace(".", "__"), c["fake"].replace(".", "__")
    return ShadowConfig.model_validate(data)


def _json(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (Decimal, uuid.UUID)):
        return float(value) if isinstance(value, Decimal) else str(value)
    return value


def _place(doc: dict[str, Any], path: list[str], value: Any) -> None:
    *parents, leaf = path
    for p in parents:
        doc = doc.setdefault(p, {})
    if value is not None:
        doc[leaf] = _json(value)


def _documents(table: Table, rows: list[tuple], seed: int) -> list[dict[str, Any]]:
    """Nested documents; array fields get one to three elements drawn from the generated values."""
    arrays = table.array_paths()
    rng = random.Random(f"{seed}:{table.fake}:arrays")
    out = []
    for i, row in enumerate(rows):
        doc: dict[str, Any] = {}
        elements: dict[str, list[dict[str, Any]]] = {}
        sizes = {real: rng.randint(1, 3) for real in arrays}
        for j, c in enumerate(table.columns):
            real = next((a for a in arrays if c.real == a or c.real.startswith(a + ".")), None)
            if real is None:
                _place(doc, c.fake.split("."), row[j])
                continue
            depth = real.count(".") + 1
            items = elements.setdefault(real, [{} for _ in range(sizes[real])])
            for k, item in enumerate(items):
                value = rows[(i + k * 7919) % len(rows)][j]
                _place(item, ["v", *c.fake.split(".")[depth:]], value)
        for real, items in elements.items():
            values = [item.get("v") for item in items if "v" in item]
            _place(doc, arrays[real].split("."), values)
        out.append(doc)
    return out


def build_database(
    config: ShadowConfig, path: Path | str = ":memory:", collections: Path | None = None
) -> dict[str, int]:
    """Fill the SQL tables in `path`; MongoDB collections go to `collections/<db>/<coll>.jsonl`."""
    with duckdb.connect(str(path)) as con:
        counts = populate(con, sql_part(config))
    mongo = [(s, t) for s, t in config.tables.values() if s.dialect == MONGODB]
    if not mongo:
        return counts
    if collections is None:
        raise SynthesisError("MongoDB collections need a directory")
    flat = _flat(config.subset({k for k, (s, _) in config.tables.items() if s.dialect == MONGODB}))
    with duckdb.connect() as con:
        populate(con, flat)
        for s, t in mongo:
            rows = con.execute(f"SELECT * FROM {s.fake}.{t.fake}").fetchall()
            target = collections / s.fake / f"{t.fake}.jsonl"
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8") as f:
                for doc in _documents(t, rows, config.seed):
                    f.write(json.dumps(doc, ensure_ascii=False) + "\n")
            counts[f"{s.fake}.{t.fake}"] = len(rows)
    return counts


def open_sandbox(
    path: Path | str, config: ShadowConfig, read_only: bool = False
) -> duckdb.DuckDBPyConnection:
    """Connection for untrusted SQL: no file or network access, and settings are locked."""
    con = duckdb.connect(str(path), read_only=read_only)
    lock_down(con, config)
    return con


def lock_down(con: duckdb.DuckDBPyConnection, config: ShadowConfig) -> None:
    schemas = ",".join(s.fake for s in config.schemas if s.dialect != MONGODB)
    if schemas:
        con.execute(f"SET search_path = '{schemas}'")
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
