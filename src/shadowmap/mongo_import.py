"""Draft the mapping of MongoDB collections from sample documents or `$jsonSchema` validators.

The input is one JSON object, by collection name:

    {"orders": [{...}, {...}], "customers": {"$jsonSchema": {...}}}

A list holds sample documents (as `mongoexport --jsonArray` writes them); an object holds a validator.
Nested fields become dotted names; every name gets a placeholder fake name to rename.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Any

from .config import MONGODB, ShadowConfig
from .ddl_import import DraftMapping, _names
from .errors import ConfigError

ISO_DATE = re.compile(r"^\d{4}-\d\d-\d\d$")
ISO_TIME = re.compile(r"^\d{4}-\d\d-\d\d[T ]\d\d:\d\d")
BSON = {
    "string": "VARCHAR", "objectId": "VARCHAR", "bool": "BOOLEAN", "int": "BIGINT", "long": "BIGINT",
    "double": "DOUBLE", "decimal": "DOUBLE", "date": "TIMESTAMP", "timestamp": "TIMESTAMP",
}  # fmt: skip
EXTENDED = {"$oid": "VARCHAR", "$date": "TIMESTAMP", "$numberLong": "BIGINT", "$numberInt": "BIGINT",
            "$numberDouble": "DOUBLE", "$numberDecimal": "DOUBLE", "$uuid": "UUID"}  # fmt: skip


class _Fields:
    """Field path -> (types seen, documents holding it)."""

    def __init__(self) -> None:
        self.types: dict[str, set[str]] = {}
        self.present: dict[str, int] = {}
        self.required: set[str] = set()
        self.arrays: set[str] = set()
        self.notes: list[str] = []

    def see(self, path: str, kind: str | None) -> None:
        self.types.setdefault(path, set())
        if kind:
            self.types[path].add(kind)

    def document(self, doc: dict, prefix: str = "") -> None:
        for key, value in doc.items():
            if not isinstance(key, str) or not key or key.startswith("$") or "." in key:
                self.notes.append("a field name with `$` or `.` was skipped")
                continue
            path = prefix + key
            self.present[path] = self.present.get(path, 0) + 1
            self._value(path, value)

    def _value(self, path: str, value: Any) -> None:
        if isinstance(value, dict) and len(value) == 1 and next(iter(value)) in EXTENDED:
            self.see(path, EXTENDED[next(iter(value))])
        elif isinstance(value, dict):
            self.document(value, path + ".")
        elif isinstance(value, list):
            if not any(path.startswith(a + ".") for a in self.arrays):
                self.arrays.add(path)
            for item in value:
                self._value(path, item)
            if not value:
                self.see(path, None)
        else:
            self.see(path, _kind(value))

    def schema(self, node: dict, prefix: str = "") -> None:
        props = node.get("properties") or {}
        required = set(node.get("required") or [])
        for key, spec in props.items():
            if not isinstance(spec, dict) or "." in key or key.startswith("$"):
                continue
            path = prefix + key
            if key in required:
                self.required.add(path)
            kinds = spec.get("bsonType", spec.get("type"))
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if "array" in kinds:
                self.arrays.add(path)
            if "array" in kinds and isinstance(spec.get("items"), dict):
                spec, kinds = spec["items"], [spec["items"].get("bsonType", spec["items"].get("type"))]
            if "object" in kinds and spec.get("properties"):
                self.schema(spec, path + ".")
            else:
                self.see(path, next((BSON[k] for k in kinds if k in BSON), "VARCHAR"))


def _kind(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT"
    if isinstance(value, float):
        return "DOUBLE"
    if isinstance(value, str) and ISO_DATE.match(value):
        return "DATE"
    if isinstance(value, str) and ISO_TIME.match(value):
        return "TIMESTAMP"
    return "VARCHAR"


def _type(kinds: set[str]) -> str:
    if kinds == {"BIGINT", "DOUBLE"}:
        return "DOUBLE"
    if kinds == {"DATE", "TIMESTAMP"}:
        return "TIMESTAMP"
    return next(iter(kinds)) if len(kinds) == 1 else "VARCHAR"


def draft_collections(text: str, database: str, taken: frozenset[str] = frozenset()) -> DraftMapping:
    """Draft one MongoDB database (a schema with `dialect: mongodb`)."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise ConfigError(f"invalid JSON at line {e.lineno}") from None  # type: ignore[attr-defined]
    if not isinstance(data, dict) or not data:
        raise ConfigError("give an object: collection name -> sample documents or {$jsonSchema: ...}")
    notes: list[str] = []
    real: set[str] = {database, *data, *taken}
    collected: dict[str, _Fields] = {}
    for name, body in data.items():
        fields = _Fields()
        if isinstance(body, dict) and isinstance(body.get("$jsonSchema"), dict):
            fields.schema(body["$jsonSchema"])
        elif isinstance(body, list) and all(isinstance(d, dict) for d in body):
            for doc in body:
                fields.document(doc)
            count = len(body)
            fields.required = {p for p, n in fields.present.items() if n == count and count}
        else:
            raise ConfigError(f"collection {name}: expected a list of documents or a $jsonSchema")
        # A sub-document is not a field of its own: only leaves are mapped.
        leaves = {p for p in fields.types if not any(q.startswith(p + ".") for q in fields.types)}
        fields.types = {p: k for p, k in fields.types.items() if p in leaves}
        if not fields.types:
            raise ConfigError(f"collection {name}: no field found")
        notes += sorted(set(fields.notes))
        collected[name] = fields
        real |= {part for p in fields.types for part in p.split(".")}
    fake_s = _names("s", 1, real, 1)[0]
    fake_t = dict(zip(collected, _names("t", len(collected), real, 2), strict=True))
    tables = []
    for name, fields in collected.items():
        prefixes = sorted(
            {".".join(p.split(".")[: i + 1]) for p in fields.types for i in range(p.count(".") + 1)}
        )
        fakes = dict(zip(prefixes, _names("c", len(prefixes), real, 2), strict=True))
        fakes["_id"] = "_id"
        columns = []
        for path in sorted(fields.types, key=lambda p: (p != "_id", p)):
            parts = path.split(".")
            fake = ".".join(fakes[".".join(parts[: i + 1])] for i in range(len(parts)))
            item: dict = {"real": path, "fake": fake, "type": _type(fields.types[path])}
            if path == "_id":
                item["primary_key"] = True
            elif path in fields.required and fields.types[path]:
                item["nullable"] = False
            columns.append(item)
        if not any(c["real"] == "_id" for c in columns):
            columns.insert(0, {"real": "_id", "fake": "_id", "type": "VARCHAR", "primary_key": True})
        table = {"real": name, "fake": fake_t[name], "columns": columns}
        arrays = sorted(
            a for a in fields.arrays if not any(a.startswith(o + ".") for o in fields.arrays if o != a)
        )
        arrays = [a for a in arrays if any(p == a or p.startswith(a + ".") for p in fields.types)]
        if arrays:
            table["arrays"] = arrays
            for c in columns:
                if any(c["real"] == a or c["real"].startswith(a + ".") for a in arrays):
                    c.pop("nullable", None)
        tables.append(table)
    schema = {"real": database, "fake": fake_s, "dialect": MONGODB, "tables": tables}
    out = {"version": 1, "seed": secrets.randbits(63), "real_dialect": "postgres", "schemas": [schema]}
    try:
        ShadowConfig.model_validate(out)
    except ValueError as e:
        raise ConfigError(
            f"the documents give an invalid mapping, fix it by hand after drafting:\n{e}"
        ) from e
    return DraftMapping(out, notes)
