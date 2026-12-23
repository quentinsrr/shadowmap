"""Draft a mapping from a dbt project: `target/manifest.json` and `target/catalog.json` (`dbt docs generate`).

The catalog gives the source tables with their columns and types, the manifest the source names. Both
are read on the real side; nothing here is shown to the agent.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .dialects import sqlglot_name
from .errors import ConfigError

ADAPTERS = {
    "postgres": "postgres", "redshift": "redshift", "snowflake": "snowflake", "bigquery": "bigquery",
    "duckdb": "duckdb", "databricks": "databricks", "spark": "spark", "sqlserver": "tsql", "fabric": "tsql",
    "synapse": "tsql", "oracle": "oracle", "mysql": "mysql", "trino": "trino", "athena": "athena",
}  # fmt: skip


@dataclass
class DbtProject:
    dialect: str
    ddl: str
    sources: dict[str, str] = field(default_factory=dict)  # source.table -> schema.table, when they differ
    models: str = ""  # glob of the model files
    notes: list[str] = field(default_factory=list)


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ConfigError(f"cannot read {path}: run `dbt docs generate` in the dbt project first") from e
    except ValueError as e:
        raise ConfigError(f"{path} is not valid JSON") from e


def read_project(root: Path, dialect: str | None = None) -> DbtProject:
    target = root / "target"
    manifest, catalog = _load(target / "manifest.json"), _load(target / "catalog.json")
    adapter = str(manifest.get("metadata", {}).get("adapter_type", "postgres"))
    dialect = dialect or ADAPTERS.get(adapter)
    if dialect is None:
        raise ConfigError(f"unknown dbt adapter {adapter!r}: pass --dialect")
    out = DbtProject(dialect=dialect, ddl="")
    statements = []
    for uid, entry in sorted(catalog.get("sources", {}).items()):
        meta = entry.get("metadata", {})
        schema, table = str(meta.get("schema", "")), str(meta.get("name", ""))
        source = manifest.get("sources", {}).get(uid, {})
        if not schema or not table:
            continue
        columns = sorted(entry.get("columns", {}).values(), key=lambda c: c.get("index", 0))
        defs = []
        for column in columns:
            try:
                kind = exp.DataType.build(str(column.get("type", "TEXT")), dialect=sqlglot_name(dialect))
            except (SqlglotError, ValueError):
                kind = exp.DataType.build("TEXT")
                out.notes.append(f"{schema}.{table}.{column.get('name')}: unknown type, read as text")
            defs.append(exp.ColumnDef(this=exp.to_identifier(str(column["name"])), kind=kind))
        if not defs:
            continue
        create = exp.Create(
            this=exp.Schema(this=exp.table_(table, db=schema), expressions=defs), kind="TABLE"
        )
        statements.append(create.sql(dialect=sqlglot_name(dialect)) + ";")
        name, written = source.get("source_name"), source.get("name")
        if name and written and (name.lower(), written.lower()) != (schema.lower(), table.lower()):
            out.sources[f"{name}.{written}"] = f"{schema.lower()}.{table.lower()}"
    if not statements:
        raise ConfigError(
            "the dbt catalog has no source table: run `dbt docs generate` with sources declared"
        )
    out.ddl = "\n".join(statements)
    model_dirs = {
        Path(n["original_file_path"]).parts[0]
        for n in manifest.get("nodes", {}).values()
        if n.get("resource_type") == "model" and n.get("original_file_path", "").endswith(".sql")
    }
    if model_dirs:
        out.models = str(root / sorted(model_dirs)[0] / "**" / "*.sql")
    return out
