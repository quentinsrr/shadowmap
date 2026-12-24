"""Declarative mapping (shadowmap.yaml): pydantic models, validation and name vocabulary."""

from __future__ import annotations

import glob
import os
import re
from collections import defaultdict
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Any, Literal

import duckdb
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlglot import exp
from sqlglot.errors import SqlglotError

from .dialects import sqlglot_name
from .errors import ConfigError

SAFE_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
SAFE_ENV = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
GENERATED = re.compile(r"^(x|lit)_[0-9a-f]{12}$")

TYPE_FAMILIES = {
    "int": {"TINYINT", "SMALLINT", "INT", "BIGINT"},
    "float": {"FLOAT", "DOUBLE", "DECIMAL"},
    "text": {"TEXT", "VARCHAR", "CHAR"},
    "bool": {"BOOLEAN"},
    "date": {"DATE"},
    "timestamp": {"TIMESTAMP", "TIMESTAMPNTZ", "TIMESTAMPTZ"},
    "uuid": {"UUID"},
    "json": {"JSON"},
}


MONGODB = "mongodb"
DBT_YAML = "dbt"  # dbt property files (models/**/*.yml)


def known_dialect(name: str) -> str:
    """A dialect name sqlglot can parse, or `mongodb`, lowercased."""
    from sqlglot.dialects.dialect import Dialect

    if name.lower() in (MONGODB, DBT_YAML):
        return name.lower()
    try:
        Dialect.get_or_raise(sqlglot_name(name.lower()))
    except ValueError as e:
        raise ValueError(f"unknown SQL dialect {name!r}") from e
    return name.lower()


@lru_cache(maxsize=1)
def reserved_words() -> frozenset[str]:
    rows = duckdb.connect().sql(
        "SELECT keyword_name FROM duckdb_keywords() WHERE keyword_category = 'reserved'"
    )
    return frozenset(r[0].lower() for r in rows.fetchall())


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EnvVar(Strict):
    real: str
    fake: str
    kind: Literal["string", "int", "bool", "url", "secret", "duckdb_path"] = "string"
    value: str | None = Field(None, description="Explicit mock value; synthesized when omitted")
    sensitive: bool = Field(True, description="Scan the workspace for the real value")

    @field_validator("real", "fake")
    @classmethod
    def _env_name(cls, v: str) -> str:
        if not SAFE_ENV.match(v):
            raise ValueError("invalid environment variable name")
        return v


class Synth(Strict):
    """Synthesis rule. Every field refers to mock values."""

    distribution: Literal["uniform", "normal"] = "uniform"
    mean: float | None = None
    std: float | None = None
    start: str = "2023-01-01"
    end: str = "2024-12-31"
    choices: list[str | int | float] | None = None
    weights: list[float] | None = None
    pattern: str | None = Field(None, description="'#' becomes a digit, '?' a lowercase letter")
    skew: float = Field(0.0, ge=0, description="Foreign keys: 0 is uniform, higher favours a few parents")

    @model_validator(mode="after")
    def _check(self) -> Synth:
        if self.weights is not None and (
            not self.choices or len(self.weights) != len(self.choices) or sum(self.weights) <= 0
        ):
            raise ValueError("weights need the same number of choices and a positive sum")
        return self


class Column(Strict):
    real: str
    fake: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    unique: bool = False
    references: str | None = Field(None, description="real schema.table.column")
    derived_from: list[str] = Field(default_factory=list, description="real schema.table.column sources")
    null_rate: float = Field(0.1, ge=0, le=1)
    min: float | None = None
    max: float | None = None
    regex: str | None = Field(None, description="Contract on mock values")
    values: dict[str, str] = Field(default_factory=dict, description="real -> fake categorical values")
    keys: dict[str, str] = Field(
        default_factory=dict, description="JSON columns: real key -> fake key, dotted for nested keys"
    )
    synth: Synth = Field(default_factory=lambda: Synth.model_validate({}))

    @field_validator("regex")
    @classmethod
    def _regex(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v

    @model_validator(mode="after")
    def _check(self) -> Column:
        if self.primary_key:
            self.nullable = False
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min is greater than max")
        if (self.min is not None or self.max is not None) and self.family not in ("int", "float"):
            raise ValueError("min/max only apply to numeric columns")
        if len(set(self.values.values())) != len(self.values):
            raise ValueError("two real values share the same fake value")
        if self.keys:
            if self.family != "json":
                raise ValueError("keys only apply to JSON columns")
            self.key_paths(forward=True)
        return self

    @property
    def family(self) -> str:
        return _type_family(self.type)

    def key_paths(self, forward: bool) -> dict[tuple[str, ...], tuple[str, ...]]:
        """Source key path -> translated key path, every prefix included. JSON keys are case-sensitive."""
        out: dict[tuple[str, ...], tuple[str, ...]] = {}
        for real, fake in self.keys.items():
            r, f = real.split("."), fake.split(".")
            if len(r) != len(f) or not all(r) or not all(f):
                raise ValueError("real and fake JSON keys must have the same depth")
            for i in range(1, len(r) + 1):
                src, dst = (tuple(r[:i]), tuple(f[:i])) if forward else (tuple(f[:i]), tuple(r[:i]))
                if out.setdefault(src, dst) != dst:
                    raise ValueError("one JSON key has two translations")
        if len(set(out.values())) != len(out):
            raise ValueError("two JSON keys share the same translation")
        return out


@lru_cache(maxsize=4096)
def _type_family(type_: str) -> str:
    """Parsing a type costs ~50 us: cached, since data generation asks once per generated value."""
    try:
        name = exp.DataType.build(type_, dialect="duckdb").this.value
    except (SqlglotError, AttributeError) as e:
        raise ValueError(f"unknown type {type_!r}") from e
    for family, names in TYPE_FAMILIES.items():
        if name in names:
            return family
    raise ValueError(f"unsupported type {type_!r}")


class Table(Strict):
    real: str
    fake: str
    rows: int = Field(100, ge=0, le=5_000_000)
    columns: list[Column] = Field(min_length=1)
    arrays: list[str] = Field(
        default_factory=list, description="MongoDB: real fields or sub-documents that hold arrays"
    )

    def array_paths(self) -> dict[str, str]:
        """Real array path -> fake array path."""
        out = {}
        for path in self.arrays:
            depth = path.count(".") + 1
            for c in self.columns:
                if c.real == path or c.real.startswith(path + "."):
                    out[path] = ".".join(c.fake.split(".")[:depth])
                    break
        return out

    def column(self, real: str) -> Column | None:
        return next((c for c in self.columns if c.real.lower() == real.lower()), None)

    @property
    def key(self) -> list[Column]:
        return [c for c in self.columns if c.primary_key]

    def is_unique(self, col: Column) -> bool:
        return col.unique or self.key == [col]


class Schema(Strict):
    real: str
    fake: str
    dialect: str | None = Field(
        None, description="SQL dialect of the database holding it; default real_dialect"
    )
    tables: list[Table] = Field(default_factory=list)

    @field_validator("dialect")
    @classmethod
    def _known_dialect(cls, value: str | None) -> str | None:
        return None if value is None else known_dialect(value)


class QuerySource(Strict):
    path: str = Field(description="Glob of real SQL files, relative to the mapping file or absolute")
    dialect: str | None = Field(None, description="SQL dialect of these files; default real_dialect")

    @field_validator("dialect")
    @classmethod
    def _known_dialect(cls, value: str | None) -> str | None:
        return None if value is None else known_dialect(value)


class AgentProfile(Strict):
    """How the coding agent is recognised and what it may reach. Nothing is agent-specific by default."""

    markers: list[str] = Field(default_factory=list, description="Env vars set by the agent in its commands")
    hosts: list[str] = Field(default_factory=list, description="Hosts the agent may reach over HTTPS")
    env: dict[str, str] = Field(default_factory=dict, description="Extra variables inside the agent sandbox")
    command: list[str] = Field(
        default_factory=list, description="Agent program and arguments, run by `agent`"
    )


class OutputColumn(Strict):
    """Expected projection of a mock query; names are fake names."""

    name: str
    type: str | None = None
    nullable: bool = True
    unique: bool = False
    min: float | None = None
    max: float | None = None
    regex: str | None = None


class QueryContract(Strict):
    name: str
    columns: list[OutputColumn] = Field(min_length=1)
    min_rows: int = 0


ColumnKey = tuple[str, str, str]
TableKey = tuple[str, str]


class ShadowConfig(Strict):
    version: Literal[1] = 1
    seed: int = Field(description="Mandatory: drives data, mock env values and pseudonyms")
    real_dialect: str = "postgres"

    @field_validator("real_dialect")
    @classmethod
    def _known_real_dialect(cls, value: str) -> str:
        if known_dialect(value) == MONGODB:
            raise ValueError("real_dialect is the default SQL dialect: set `dialect: mongodb` on schemas")
        return known_dialect(value)

    real_env_file: str | None = None
    env: list[EnvVar] = Field(default_factory=list)
    schemas: list[Schema] = Field(default_factory=list)
    functions: dict[str, str] = Field(default_factory=dict, description="real -> fake function names")
    safe_identifiers: list[str] = Field(default_factory=list, description="Aliases the agent may see")
    safe_literals: list[str] = Field(default_factory=list, description="Literals the agent may see")
    mask_numbers: bool = Field(True, description="Pseudonymise numbers compared to data (filters, values)")
    allow_terms: list[str] = Field(default_factory=list, description="Real names the text scanner ignores")
    queries: list[str | QuerySource] = Field(default_factory=list, description="Globs of real SQL files")
    contracts: list[QueryContract] = Field(default_factory=list)
    dbt_sources: dict[str, str] = Field(
        default_factory=dict, description="dbt `source.table` -> real `schema.table`, when they differ"
    )
    agent: AgentProfile = Field(default_factory=AgentProfile)

    # ---- lookups -------------------------------------------------------------------------------
    def schema_dialect(self, schema: Schema) -> str:
        return schema.dialect or self.real_dialect

    @property
    def dialects(self) -> list[str]:
        """Every dialect of the project, the default first."""
        out = [self.real_dialect]
        for d in [*(s.dialect for s in self.schemas), *(getattr(q, "dialect", None) for q in self.queries)]:
            if d and d not in out:
                out.append(d)
        return out

    @cached_property
    def tables(self) -> dict[TableKey, tuple[Schema, Table]]:
        """Tables indexed by their real (schema, table) names, lowercased."""
        return {(s.real.lower(), t.real.lower()): (s, t) for s in self.schemas for t in s.tables}

    def lookup(self, ref: str) -> tuple[ColumnKey, Column]:
        parts = ref.lower().split(".")
        if len(parts) != 3:
            raise ValueError(f"reference {ref!r} must be schema.table.column")
        entry = self.tables.get((parts[0], parts[1]))
        col = entry[1].column(parts[2]) if entry else None
        if col is None:
            raise ValueError(f"reference {ref!r} does not exist in the mapping")
        return (parts[0], parts[1], parts[2]), col

    def contract(self, name: str) -> QueryContract:
        for c in self.contracts:
            if c.name == name:
                return c
        raise ConfigError(f"no contract named {name!r}")

    # ---- vocabulary ----------------------------------------------------------------------------
    def _pairs(self) -> list[tuple[str, str]]:
        """Every (real, fake) name pair; nested MongoDB fields count once per level."""
        pairs = []
        for s in self.schemas:
            pairs.append((s.real, s.fake))
            for t in s.tables:
                pairs.append((t.real, t.fake))
                for c in t.columns:
                    pairs.extend(zip(c.real.split("."), c.fake.split("."), strict=False))
                    for r, f in c.keys.items():
                        pairs.extend(zip(r.split("."), f.split("."), strict=False))
        return list(dict.fromkeys(pairs))

    @cached_property
    def real_to_fake(self) -> dict[str, dict[str, str]]:
        """lowercase real name -> {lowercase fake name: declared spelling}, all SQL objects together."""
        out: dict[str, dict[str, str]] = defaultdict(dict)
        for r, f in self._pairs():
            out[r.lower()][f.lower()] = f
        return dict(out)

    @cached_property
    def fake_to_real(self) -> dict[str, dict[str, str]]:
        out: dict[str, dict[str, str]] = defaultdict(dict)
        for r, f in self._pairs():
            out[f.lower()][r.lower()] = r
        return dict(out)

    @cached_property
    def sensitive_names(self) -> frozenset[str]:
        """Real names the agent must not see. A name mapped to itself is declared non sensitive."""
        pairs = self._pairs() + [(e.real, e.fake) for e in self.env] + list(self.functions.items())
        return frozenset(r.lower() for r, f in pairs if r.lower() != f.lower())

    @cached_property
    def value_pairs(self) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        fwd: dict[str, set[str]] = defaultdict(set)
        rev: dict[str, set[str]] = defaultdict(set)
        for s in self.schemas:
            for t in s.tables:
                for c in t.columns:
                    for r, f in c.values.items():
                        fwd[r].add(f)
                        rev[f].add(r)
        return dict(fwd), dict(rev)

    # ---- validation ----------------------------------------------------------------------------
    @model_validator(mode="after")
    def _validate(self) -> ShadowConfig:
        self._check_nested()
        self._check_dbt_sources()
        self._check_duplicates()
        self._check_fake_names()
        self._check_references()
        return self

    def _check_dbt_sources(self) -> None:
        targets: set[str] = set()
        for source, target in self.dbt_sources.items():
            parts = target.lower().split(".")
            if source.count(".") != 1 or len(parts) != 2 or tuple(parts) not in self.tables:
                raise ValueError(
                    f"dbt_sources: {source!r} must map source.table to a schema.table of the mapping"
                )
            if target.lower() in targets:
                raise ValueError(f"dbt_sources: two sources map to {target!r}")
            targets.add(target.lower())

    def _check_nested(self) -> None:
        """Dotted names are nested MongoDB fields: same depth on both sides, one fake name per prefix."""
        for s in self.schemas:
            for t in s.tables:
                prefixes: dict[str, str] = {}
                for c in t.columns:
                    real, fake = c.real.split("."), c.fake.split(".")
                    if len(real) == 1 and len(fake) == 1:
                        continue
                    if s.dialect != MONGODB:
                        raise ValueError(f"{s.real}.{t.real}: dotted column names need `dialect: mongodb`")
                    if len(real) != len(fake) or not all(real) or not all(fake):
                        raise ValueError(f"{t.real}.{c.real}: real and fake names must have the same depth")
                    for i in range(1, len(real)):
                        r, f = ".".join(real[:i]), ".".join(fake[:i])
                        if prefixes.setdefault(r, f) != f:
                            raise ValueError(f"{t.real}.{r}: one real field has two fake names")
                    if c.references or c.derived_from:
                        raise ValueError(f"{t.real}.{c.real}: nested fields cannot reference other columns")
                if t.arrays and s.dialect != MONGODB:
                    raise ValueError(f"{s.real}.{t.real}: arrays need `dialect: mongodb`")
                for path in t.arrays:
                    if path not in t.array_paths():
                        raise ValueError(f"{t.real}: array {path!r} is not a field of the collection")
                    if any(o != path and path.startswith(o + ".") for o in t.arrays):
                        raise ValueError(f"{t.real}: arrays inside arrays are not supported ({path!r})")
                    if any(c.primary_key or c.unique for c in t.columns if c.real.startswith(path)):
                        raise ValueError(f"{t.real}: a key cannot sit in an array ({path!r})")
                for c in t.columns:
                    if "." not in c.real and c.real in prefixes:
                        raise ValueError(f"{t.real}.{c.real} is both a field and a sub-document")

    def _check_duplicates(self) -> None:
        def unique(items: list[Any], where: str) -> None:
            for side in ("real", "fake"):
                seen: set[str] = set()
                for item in items:
                    name = getattr(item, side).lower()
                    if name in seen:
                        raise ValueError(f"collision: duplicate {side} name {name!r} in {where}")
                    seen.add(name)

        unique(self.env, "env")
        unique(self.schemas, "schemas")
        for s in self.schemas:
            unique(s.tables, f"schema {s.real!r}")
            for t in s.tables:
                unique(t.columns, f"table {s.real}.{t.real}")
        fakes = [f.lower() for f in self.functions.values()]
        if len(set(fakes)) != len(fakes):
            raise ValueError("collision: two functions share the same fake name")
        names = [c.name for c in self.contracts]
        if len(set(names)) != len(names):
            raise ValueError("duplicate contract name")

    def _check_fake_names(self) -> None:
        for _, fake in self._pairs():
            if not SAFE_NAME.match(fake):
                raise ValueError(f"fake name {fake!r} must match {SAFE_NAME.pattern}")
            if fake in reserved_words():
                raise ValueError(f"fake name {fake!r} is a reserved SQL keyword")
            if GENERATED.match(fake):
                raise ValueError(f"fake name {fake!r} uses a prefix reserved for pseudonyms")
        visible = {f.lower() for _, f in self._pairs()}
        visible |= {e.fake.lower() for e in self.env} | {f.lower() for f in self.functions.values()}
        visible |= {n.lower() for n in self.safe_identifiers} | {c.name.lower() for c in self.contracts}
        clash = sorted(visible & self.sensitive_names)
        if clash:
            raise ValueError(f"collision: {clash} are visible to the agent but are also sensitive real names")
        shadowed = sorted({n.lower() for n in self.safe_identifiers} & set(self.fake_to_real))
        if shadowed:
            raise ValueError(f"collision: safe_identifiers {shadowed} are already fake names")
        fwd, rev = self.value_pairs
        clash = sorted(set(self.safe_literals) & (set(fwd) | set(rev)))
        if clash:
            raise ValueError(f"collision: safe_literals {clash} are also mapped values")

    def _check_references(self) -> None:
        edges: dict[TableKey, set[TableKey]] = defaultdict(set)
        for key, (_, t) in self.tables.items():
            for c in t.columns:
                _ = c.family  # raises on unsupported types
                for src in c.derived_from:
                    self.lookup(src)
                if not c.references:
                    continue
                target, parent = self.lookup(c.references)
                if (self.tables[target[:2]][0].dialect == MONGODB) != (
                    self.tables[key][0].dialect == MONGODB
                ):
                    raise ValueError(f"{c.references!r}: a reference cannot cross from MongoDB to SQL")
                if not self.tables[target[:2]][1].is_unique(parent):
                    raise ValueError(f"{c.references!r} is referenced but is neither primary key nor unique")
                if parent.family != c.family:
                    raise ValueError(f"foreign key {t.real}.{c.real} and {c.references} differ in type")
                if target == (*key, c.real.lower()):
                    raise ValueError(f"{c.references!r} references itself")
                if target[:2] != key:
                    edges[key].add(target[:2])
                elif not c.nullable:
                    raise ValueError(f"self-referencing column {t.real}.{c.real} must be nullable")
        done: set[TableKey] = set()

        def visit(node: TableKey, path: tuple[TableKey, ...]) -> None:
            if node in path:
                raise ValueError(f"foreign key cycle: {' -> '.join('.'.join(p) for p in (*path, node))}")
            if node not in done:
                for nxt in sorted(edges[node]):
                    visit(nxt, (*path, node))
                done.add(node)

        for key in self.tables:
            visit(key, ())

    # ---- slicing -------------------------------------------------------------------------------
    def subset(self, keep: set[TableKey]) -> ShadowConfig:
        """Same mapping restricted to some tables; foreign keys leaving the subset become plain columns."""
        data = self.model_dump()
        for s in data["schemas"]:
            s["tables"] = [t for t in s["tables"] if (s["real"].lower(), t["real"].lower()) in keep]
            for t in s["tables"]:
                for c in t["columns"]:
                    if c["references"] and tuple(c["references"].lower().split(".")[:2]) not in keep:
                        c["references"] = None
                    c["derived_from"] = [
                        d for d in c["derived_from"] if tuple(d.lower().split(".")[:2]) in keep
                    ]
        data["schemas"] = [s for s in data["schemas"] if s["tables"]]
        return ShadowConfig.model_validate(data)


def load_config(path: str | Path) -> ShadowConfig:
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"cannot read {path}: {e.strerror}") from e
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a mapping")
    try:
        return ShadowConfig.model_validate(data)
    except ValidationError as e:
        lines = [
            f"  {'.'.join(map(str, d['loc'])) or 'config'}: {d['msg'].removeprefix('Value error, ')}"
            for d in e.errors()
        ]
        raise ConfigError(f"invalid {path}:\n" + "\n".join(lines)) from e


def query_sources(config: ShadowConfig, base: Path) -> dict[Path, str]:
    """Files matched by the `queries` globs, with their dialect. Relative globs start at the config."""
    found: dict[Path, str] = {}
    for entry in config.queries:
        pattern, dialect = (entry, None) if isinstance(entry, str) else (entry.path, entry.dialect)
        pattern = os.path.expanduser(pattern)
        root = Path(pattern) if os.path.isabs(pattern) else base / pattern
        matches = {Path(p).resolve() for p in glob.glob(str(root), recursive=True) if os.path.isfile(p)}
        if not matches:
            raise ConfigError(f"queries pattern {pattern!r} matches no file")
        for path in matches:
            by_suffix = {".json": MONGODB, ".yml": DBT_YAML, ".yaml": DBT_YAML}
            chosen = dialect or by_suffix.get(path.suffix.lower(), config.real_dialect)
            if found.setdefault(path, chosen) != chosen:
                raise ConfigError(f"{path} is matched by two query patterns with different dialects")
    return dict(sorted(found.items()))


def sql_files(config: ShadowConfig, base: Path) -> list[Path]:
    return list(query_sources(config, base))
