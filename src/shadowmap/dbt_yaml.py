"""dbt property files (`models/**/*.yml`): model and column names, tests, descriptions.

Model names become the pseudonyms of their files, column names follow the model's own output columns, the
values of `accepted_values` are translated like literals, and free text (descriptions) becomes a reversible
pseudonym. Keys and tests outside the list below are refused.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import yaml

from .dbt import Models
from .env_guard import LeakGuard
from .errors import UnknownIdentifierError, UnsupportedSQLError
from .pseudonyms import Names
from .resolver import Statement

if TYPE_CHECKING:
    from .rewriter import Rewriter

DBT_YAML = "dbt"
SUFFIX = ".yml"
SIMPLE_TESTS = {"unique", "not_null"}
MATERIALIZED = {"table", "view", "incremental", "ephemeral"}
DATA_TYPE = re.compile(r"^[A-Za-z][A-Za-z0-9_ ]*(\([0-9, ]+\))?$")


class _Walk:
    def __init__(self, rewriter: Rewriter, forward: bool) -> None:
        self.rewriter, self.forward = rewriter, forward
        self.names = Names(rewriter.config, "forward" if forward else "reverse", rewriter.store)
        self.models = Models(rewriter)

    def text(self, value: Any) -> Any:
        if value is None or value == "":
            return value
        if not isinstance(value, str):
            raise UnsupportedSQLError("descriptions must be text")
        if self.forward:
            # A long text is never a pseudonym collision risk: the HMAC is over the whole text.
            return self.names._pseudonym("lit", value, self.rewriter.store.literals)
        return self.names.literal(value, None)

    def model(self, name: Any) -> tuple[str, dict[str, Any]]:
        """The model on the other side, and its columns: name -> (other name, base column or None)."""
        if not isinstance(name, str):
            raise UnsupportedSQLError("a model name must be text")
        side = "real" if self.forward else "fake"
        real = self.models.real_name(name, side)
        outputs = self.models.outputs(real)
        columns = {}
        for o in outputs:
            here, there = (o.src, o.dst) if self.forward else (o.dst, o.src)
            column = self.rewriter.config.lookup(".".join(o.direct))[1] if o.direct else None
            columns[here.lower()] = (there, column)
        return (self.rewriter.file_name(real) if self.forward else real), columns

    def column_name(self, columns: dict[str, Any], name: Any) -> tuple[str, Any]:
        if not isinstance(name, str) or name.lower() not in columns:
            raise UnknownIdentifierError(
                "a column is not an output of its model"
                if self.forward
                else f"column {name!r} is not an output of its model"
            )
        return columns[name.lower()]

    def value(self, v: Any, column: Any) -> Any:
        if isinstance(v, bool) or v is None:
            return v
        if isinstance(v, (int, float)):
            fake = self.names.number(repr(v) if isinstance(v, float) else str(v))
            return int(fake) if isinstance(v, int) else float(fake)
        if isinstance(v, str):
            return self.names.literal(v, column.values if column is not None else None)
        raise UnsupportedSQLError("accepted values must be text or numbers")

    def ref(self, text: Any) -> str:
        match = re.fullmatch(r"\s*ref\(\s*(['\"])([^'\"]+)\1\s*\)\s*", text if isinstance(text, str) else "")
        if not match:
            raise UnsupportedSQLError("relationships `to` must be ref('model')")
        name, _ = self.model(match.group(2))
        return f"ref('{name}')"

    def tests(self, items: Any, columns: dict[str, Any], column: Any) -> list:
        if not isinstance(items, list):
            raise UnsupportedSQLError("tests must be a list")
        out: list = []
        for test in items:
            if isinstance(test, str) and test in SIMPLE_TESTS:
                out.append(test)
                continue
            if not (isinstance(test, dict) and len(test) == 1):
                raise UnsupportedSQLError(
                    "only unique, not_null, accepted_values and relationships tests are supported"
                )
            ((kind, args),) = test.items()
            if not isinstance(args, dict):
                raise UnsupportedSQLError(f"{kind} needs arguments")
            if kind in SIMPLE_TESTS:
                out.append({kind: self.config(args, {"severity"})})
            elif kind == "accepted_values":
                values = args.get("values")
                if not isinstance(values, list) or set(args) - {"values", "quote", "severity"}:
                    raise UnsupportedSQLError("accepted_values takes values (and quote, severity)")
                done = {**args, "values": [self.value(v, column) for v in values]}
                out.append({kind: done})
            elif kind == "relationships":
                if set(args) - {"to", "field", "severity"} or "to" not in args or "field" not in args:
                    raise UnsupportedSQLError("relationships takes to and field (and severity)")
                to = self.ref(args["to"])
                match = re.search(r"\(\s*['\"]([^'\"]+)", args["to"])
                _, parent = self.model(match.group(1))
                field, _ = self.column_name(parent, args["field"])
                out.append({kind: {**args, "to": to, "field": field}})
            else:
                raise UnsupportedSQLError(
                    "only unique, not_null, accepted_values and relationships tests are supported"
                )
        return out

    def config(self, args: dict, allowed: set[str]) -> dict:
        if set(args) - allowed:
            raise UnsupportedSQLError("unsupported test or config option")
        for key, value in args.items():
            if key == "severity" and value not in ("warn", "error"):
                raise UnsupportedSQLError("severity is warn or error")
            if key == "materialized" and value not in MATERIALIZED:
                raise UnsupportedSQLError("unsupported materialization")
        return dict(args)

    def column(self, item: Any, columns: dict[str, Any]) -> dict:
        if not isinstance(item, dict) or set(item) - {
            "name",
            "description",
            "data_type",
            "tests",
            "data_tests",
        }:
            raise UnsupportedSQLError("a column has name, description, data_type and tests")
        name, column = self.column_name(columns, item.get("name"))
        out: dict = {}
        for key, value in item.items():
            if key == "name":
                out[key] = name
            elif key == "description":
                out[key] = self.text(value)
            elif key == "data_type":
                if not isinstance(value, str) or not DATA_TYPE.match(value):
                    raise UnsupportedSQLError("data_type must be a type name")
                out[key] = value
            else:
                out[key] = self.tests(value, columns, column)
        return out

    def model_entry(self, item: Any) -> dict:
        if not isinstance(item, dict) or set(item) - {
            "name",
            "description",
            "columns",
            "tests",
            "data_tests",
            "config",
        }:
            raise UnsupportedSQLError("a model has name, description, columns, tests and config")
        name, columns = self.model(item.get("name"))
        out: dict = {}
        for key, value in item.items():
            if key == "name":
                out[key] = name
            elif key == "description":
                out[key] = self.text(value)
            elif key == "columns":
                if not isinstance(value, list):
                    raise UnsupportedSQLError("columns must be a list")
                out[key] = [self.column(c, columns) for c in value]
            elif key == "config":
                if not isinstance(value, dict):
                    raise UnsupportedSQLError("config must be a mapping")
                out[key] = self.config(value, {"materialized"})
            else:
                out[key] = self.tests(value, columns, None)
        return out

    def document(self, doc: Any) -> dict:
        if not isinstance(doc, dict) or set(doc) - {"version", "models"}:
            raise UnsupportedSQLError(
                "a dbt property file has version and models (sources are not supported yet)"
            )
        if doc.get("version", 2) != 2:
            raise UnsupportedSQLError("only version: 2 property files are supported")
        models = doc.get("models") or []
        if not isinstance(models, list):
            raise UnsupportedSQLError("models must be a list")
        return {"version": 2, "models": [self.model_entry(m) for m in models]}


def _load(text: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" at line {mark.line + 1}" if mark else ""
        raise UnsupportedSQLError(f"invalid YAML{where}") from None


def render(doc: Any) -> str:
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=10_000)


class DbtYamlRewriter:
    """Same interface as `Rewriter`, for dbt property files."""

    suffix = SUFFIX

    def __init__(self, parent: Rewriter) -> None:
        self.parent = parent
        self.config, self.store = parent.config, parent.store
        self._guard = LeakGuard(parent.config)

    @property
    def dialect(self) -> str:
        return DBT_YAML

    def using(self, dialect: str | None) -> Any:
        return self.parent.using(dialect) if dialect else self

    def forward(self, text: str) -> str:
        source = _load(text)
        out = render(_Walk(self.parent, True).document(source))
        back = _Walk(self.parent.scratch(), False).document(_load(out))
        if render(back) != render(_canonical(source)):
            raise UnsupportedSQLError("the property file does not survive the round trip")
        self._guard.enforce(self._guard.scan_text(out, "rewritten property file"))
        return out

    def reverse(self, text: str) -> str:
        return render(_Walk(self.parent, False).document(_load(text)))

    def normalize(self, text: str, side: str = "real") -> str:
        return render(_canonical(_load(text)))

    def analyze(self, text: str, side: str) -> list[Statement]:
        _Walk(self.parent.scratch(), side == "real").document(_load(text))
        return [Statement()]

    def file_name(self, stem: str) -> str:
        return self.parent.file_name(stem)


def _canonical(doc: Any) -> Any:
    """The document as written back: version 2 first."""
    if isinstance(doc, dict) and "models" in doc:
        return {"version": 2, "models": doc.get("models") or []}
    return doc
