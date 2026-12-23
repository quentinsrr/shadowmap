"""The mapping file, edited in place: comments and layout survive, every save is validated as a whole."""

from __future__ import annotations

import copy
import csv
import hashlib
import io
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from .config import ShadowConfig
from .ddl_import import draft_mapping
from .errors import ConfigError, ShadowmapError

#: Dialects offered in the interface; any dialect sqlglot knows is accepted in the file.
DIALECTS = (
    "postgres", "oracle", "duckdb", "mysql", "tsql", "snowflake", "bigquery", "sqlite", "redshift", "mongodb",
)  # fmt: skip
LISTS = ("safe_identifiers", "safe_literals", "allow_terms", "agent.markers", "agent.hosts", "agent.command")


class Conflict(ShadowmapError):
    """The mapping file changed since the page read it."""


# Words that name a kind of value, not a business: sharing them reveals nothing.
GENERIC = frozenset(
    "key url uri dsn date time name code type num count amount total status flag ref label value "
    "start end created updated".split()
)


CSV_HEADER = ("kind", "scope", "real", "fake")
STANDARD = frozenset({"_id"})  # names every database of a kind has: showing them reveals nothing


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if len(t) >= 3 and t not in GENERIC}


def name_warnings(real: str, fake: str) -> list[str]:
    """Reasons why a fake name may still reveal the real one."""
    out = []
    if fake.lower() == real.lower() and real not in STANDARD:
        out.append("same as the real name")
    elif shared := sorted(_tokens(real) & _tokens(fake)):
        out.append(f"shares {', '.join(shared)} with the real name")
    elif len(fake) >= 4 and fake.lower() in real.lower():
        out.append("contained in the real name")
    return out


def _follow_prefix(doc: Any, path: list[Any], old: str, new: str) -> None:
    """Nested MongoDB fields share their parents' fake names: a parent's new name reaches its siblings."""
    if len(path) != 6 or path[4] != "columns":
        return
    old_parts, new_parts = old.split("."), new.split(".")
    if len(old_parts) != len(new_parts) or len(old_parts) < 2:
        return
    table = doc["schemas"][path[1]]["tables"][path[3]]
    for depth in range(1, len(old_parts)):
        before, after = ".".join(old_parts[:depth]), ".".join(new_parts[:depth])
        if before == after:
            continue
        for column in table.get("columns") or []:
            fake = str(column.get("fake", ""))
            if fake.startswith(before + "."):
                column["fake"] = after + fake[len(before) :]


def _keep_parents(first: str, current: str, requested: str) -> str:
    """Parent levels the change leaves as they were keep their current name, renamed by a sibling meanwhile.

    Without this, the second of two sibling changes saved together put the old parent name back.
    """
    a, b, c = first.split("."), current.split("."), requested.split(".")
    if not len(a) == len(b) == len(c):
        return requested
    return ".".join([b[i] if c[i] == a[i] else c[i] for i in range(len(c) - 1)] + [c[-1]])


def _at(doc: Any, path: list[Any]) -> Any:
    for step in path:
        doc = doc[step]
    return doc


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


class MappingFile:
    """The mapping file, edited in place so that comments and layout survive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.width = 4096

    def read(self) -> tuple[str, str]:
        text = self.path.read_text(encoding="utf-8")
        return text, hashlib.sha256(text.encode()).hexdigest()[:16]

    def _edit(self, version: str, change: Callable[[Any], None]) -> None:
        text, current = self.read()
        if version != current:
            raise Conflict("the mapping file changed since this page loaded it: reload the page")
        doc = self.yaml.load(text)
        change(doc)
        buffer = io.StringIO()
        self.yaml.dump(doc, buffer)
        new = buffer.getvalue()
        try:
            ShadowConfig.model_validate(yaml.safe_load(new))
        except ValidationError as e:
            raise ConfigError("; ".join(_message(err) for err in e.errors())) from e
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".shadowmap-", suffix=".yaml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new)
            os.chmod(tmp, self.path.stat().st_mode & 0o777)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- names ---------------------------------------------------------------------------------
    def rows(self) -> dict[str, Any]:
        text, version = self.read()
        doc = yaml.safe_load(text) or {}
        rows: list[dict[str, Any]] = []

        default = str(doc.get("real_dialect") or "postgres").lower()

        def add(kind: str, where: list[Any], node: dict, scope: str, schema: Any = None) -> None:
            real, fake = str(node.get("real", "")), str(node.get("fake", ""))
            rows.append(
                {
                    "kind": kind,
                    "path": where,
                    "scope": scope,
                    "schema": str(schema.get("real", "")) if schema else "",
                    "database": str(schema.get("dialect") or default).lower() if schema else "",
                    "real": real,
                    "fake": fake,
                    "warnings": name_warnings(real, fake),
                }
            )

        for i, env in enumerate(doc.get("env") or []):
            add("env", ["env", i], env, "env")
        for i, schema in enumerate(doc.get("schemas") or []):
            add("schema", ["schemas", i], schema, "schemas", schema)
            for j, table in enumerate(schema.get("tables") or []):
                add("table", ["schemas", i, "tables", j], table, f"{schema.get('real')}", schema)
                for k, column in enumerate(table.get("columns") or []):
                    where = ["schemas", i, "tables", j, "columns", k]
                    add("column", where, column, f"{schema.get('real')}.{table.get('real')}", schema)
                    for real, fake in (column.get("keys") or {}).items():
                        scope = f"{schema.get('real')}.{table.get('real')}.{column.get('real')}"
                        add("json key", [*where, "keys", real], {"real": real, "fake": fake}, scope, schema)
        for real, fake in (doc.get("functions") or {}).items():
            rows.append(
                {
                    "kind": "function",
                    "path": ["functions", real],
                    "scope": "functions",
                    "schema": "",
                    "database": "",
                    "real": real,
                    "fake": fake,
                    "warnings": name_warnings(real, str(fake)),
                }
            )
        return {"version": version, "rows": rows, "generic": sorted(GENERIC)}

    def rename(self, changes: list[dict[str, Any]], version: str) -> int:
        """Apply `[{path, fake}]`, validate the whole mapping, then replace the file atomically."""

        def change(doc: Any) -> None:
            original = copy.deepcopy(doc)
            for item in changes:
                path, fake = item.get("path"), item.get("fake")
                if not isinstance(path, list) or not path or not isinstance(fake, str):
                    raise ConfigError(f"invalid change {item!r}")
                node = doc
                in_dict = path[0] == "functions" or (len(path) > 2 and path[-2] == "keys")
                try:
                    for step in path[:-1] if in_dict else path:
                        node = node[step]
                except (KeyError, IndexError, TypeError) as e:
                    raise ConfigError(f"no mapping entry at {path!r}") from e
                if in_dict:
                    if not isinstance(node, dict) or path[-1] not in node:
                        raise ConfigError(f"no mapping entry at {path!r}")
                    old = str(node[path[-1]])
                    if path[0] != "functions":
                        fake = _keep_parents(str(_at(original, path)), old, fake)
                        # Nested keys share their parent's fake name: renaming the parent renames them.
                        for key, value in list(node.items()):
                            if str(value).startswith(old + "."):
                                node[key] = fake + str(value)[len(old) :]
                    node[path[-1]] = fake
                elif isinstance(node, dict) and "fake" in node:
                    fake = _keep_parents(str(_at(original, path)["fake"]), str(node["fake"]), fake)
                    _follow_prefix(doc, path, str(node["fake"]), fake)
                    node["fake"] = fake
                else:
                    raise ConfigError(f"no mapping entry at {path!r}")

        self._edit(version, change)
        return len(changes)

    def export_csv(self) -> str:
        """Every name as `kind,scope,real,fake`: rename in a spreadsheet, then `import_csv`."""
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(CSV_HEADER)
        for row in self.rows()["rows"]:
            writer.writerow([row["kind"], row["scope"], row["real"], row["fake"]])
        return out.getvalue()

    def import_csv(self, text: str, version: str) -> int:
        """Apply the fake names of a CSV written by `export_csv`; only changed rows are written."""
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
        header = next(reader, None)
        if header is None or [h.strip().lower() for h in header[:4]] != list(CSV_HEADER):
            raise ConfigError(f"the CSV must start with the columns {', '.join(CSV_HEADER)}")
        rows = {(r["kind"], r["scope"], r["real"]): r for r in self.rows()["rows"]}
        changes, seen = [], set()
        for number, line in enumerate(reader, start=2):
            if not any(cell.strip() for cell in line):
                continue
            if len(line) < 4:
                raise ConfigError(f"line {number}: expected 4 columns")
            kind, scope, real, fake = (cell.strip() for cell in line[:4])
            row = rows.get((kind, scope, real))
            if row is None:
                raise ConfigError(f"line {number}: no {kind} with this real name in the mapping")
            if (kind, scope, real) in seen:
                raise ConfigError(f"line {number}: this name appears twice")
            seen.add((kind, scope, real))
            if fake and fake != row["fake"]:
                changes.append({"path": row["path"], "fake": fake})
        if changes:
            self.rename(changes, version)
        return len(changes)

    # ---- settings ------------------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        text, version = self.read()
        config = ShadowConfig.model_validate(yaml.safe_load(text))
        return {
            "version": version,
            "seed": config.seed,
            "dialects": list(dict.fromkeys([*DIALECTS, *config.dialects])),
            "schemas": [
                {
                    "index": i,
                    "real": s.real,
                    "fake": s.fake,
                    "dialect": s.dialect or "",
                    "tables": len(s.tables),
                }
                for i, s in enumerate(config.schemas)
            ],
            "values": {
                "real_dialect": config.real_dialect,
                "mask_numbers": config.mask_numbers,
                "real_env_file": config.real_env_file or "",
                "queries": [
                    {"path": q, "dialect": ""}
                    if isinstance(q, str)
                    else {"path": q.path, "dialect": q.dialect or ""}
                    for q in config.queries
                ],
                "safe_identifiers": config.safe_identifiers,
                "safe_literals": config.safe_literals,
                "allow_terms": config.allow_terms,
                "agent.markers": config.agent.markers,
                "agent.hosts": config.agent.hosts,
                "agent.env": config.agent.env,
                "agent.command": config.agent.command,
            },
        }

    def save_settings(self, values: dict[str, Any], version: str) -> None:
        known = {"real_dialect", "mask_numbers", "real_env_file", "agent.env", "queries", "schemas", *LISTS}
        if unknown := set(values) - known:
            raise ConfigError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        defaults = {"real_dialect": "postgres", "mask_numbers": True}

        def change(doc: Any) -> None:
            for key, value in values.items():
                if key == "queries":
                    doc_queries(doc, value)
                    continue
                if key == "schemas":
                    schema_dialects(doc, value)
                    continue
                if key in LISTS and not (
                    isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
                ):
                    raise ConfigError(f"{key} must be a list of non-empty texts")
                if key == "agent.env" and not (
                    isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
                ):
                    raise ConfigError("agent.env must map names to texts")
                parent, name = doc, key
                if key.startswith("agent."):
                    name = key.split(".", 1)[1]
                    if "agent" not in doc:
                        if _empty(value):
                            continue
                        doc["agent"] = CommentedMap()
                    parent = doc["agent"]
                if _empty(value) or (name not in parent and defaults.get(key) == value):
                    parent.pop(name, None)
                else:
                    parent[name] = value
            if "agent" in doc and not doc["agent"]:
                del doc["agent"]

        self._edit(version, change)

    # ---- databases -----------------------------------------------------------------------------
    def import_ddl(self, sql: str, dialect: str, default_schema: str, version: str) -> tuple[int, list[str]]:
        """Add the schemas of another database, drafted from its DDL, with their dialect."""
        result: dict[str, Any] = {}

        def change(doc: Any) -> None:
            schemas = doc.setdefault("schemas", [])
            existing = {str(s.get("real", "")).lower() for s in schemas}
            taken = {str(s.get("fake", "")) for s in schemas}
            taken |= {str(t.get("fake", "")) for s in schemas for t in s.get("tables") or []}
            draft = draft_mapping(sql, dialect, default_schema, taken=frozenset(taken))
            for schema in draft.data["schemas"]:
                if schema["real"].lower() in existing:
                    raise ConfigError(f"schema {schema['real']} is already in the mapping")
                node = CommentedMap()
                node["real"], node["fake"] = schema["real"], schema["fake"]
                if dialect.lower() != str(doc.get("real_dialect", "postgres")).lower():
                    node["dialect"] = dialect.lower()
                node["tables"] = [_table(t) for t in schema["tables"]]
                schemas.append(node)
            result["tables"] = sum(len(s["tables"]) for s in draft.data["schemas"])
            result["notes"] = draft.notes

        self._edit(version, change)
        return result["tables"], result["notes"]


def _table(table: dict[str, Any]) -> CommentedMap:
    node = CommentedMap()
    node["real"], node["fake"], node["rows"] = table["real"], table["fake"], 100
    columns = []
    for column in table["columns"]:
        item = CommentedMap(column)
        item.fa.set_flow_style()
        columns.append(item)
    node["columns"] = columns
    if table.get("arrays"):
        node["arrays"] = table["arrays"]
    return node


def doc_queries(doc: Any, value: Any) -> None:
    if not isinstance(value, list):
        raise ConfigError("queries must be a list")
    out: list[Any] = []
    for item in value:
        path = item.get("path", "").strip() if isinstance(item, dict) else str(item).strip()
        dialect = (item.get("dialect") or "").strip() if isinstance(item, dict) else ""
        if not path:
            continue
        if dialect:
            entry = CommentedMap()
            entry["path"], entry["dialect"] = path, dialect.lower()
            entry.fa.set_flow_style()
            out.append(entry)
        else:
            out.append(path)
    if out:
        doc["queries"] = out
    else:
        doc.pop("queries", None)


def schema_dialects(doc: Any, value: Any) -> None:
    """`value` maps schema indexes to a dialect, or to "" for the default one."""
    if not isinstance(value, dict):
        raise ConfigError("schemas must map indexes to dialects")
    schemas = doc.get("schemas") or []
    for index, dialect in value.items():
        try:
            node = schemas[int(index)]
        except (ValueError, IndexError) as e:
            raise ConfigError(f"no schema at index {index}") from e
        if dialect:
            node["dialect"] = str(dialect).lower()
        else:
            node.pop("dialect", None)


def _message(error: Any) -> str:
    where = ".".join(str(p) for p in error.get("loc", ()))
    msg = str(error["msg"]).removeprefix("Value error, ")
    return f"{where}: {msg}" if where else msg
