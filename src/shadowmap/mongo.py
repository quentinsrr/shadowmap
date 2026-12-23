"""MongoDB queries as JSON files: `find` and `aggregate`, translated on their structure.

A query file is one JSON object:

    {"collection": "orders", "find": {...}, "projection": {...}, "sort": {...}, "limit": 10}
    {"collection": "orders", "aggregate": [{"$match": {...}}, {"$group": {...}}]}

`db` names the database (a schema of the mapping) when a collection name is not unique.
Collections are the tables of schemas declared with `dialect: mongodb`, fields their columns;
nested fields are dotted names (`address.city`). Every key and value is walked with the shape of the
current document: an unknown field, operator or stage raises instead of passing through.
"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass, field
from typing import Any

from .config import Column, ShadowConfig, Table
from .env_guard import LeakGuard
from .errors import UnknownIdentifierError, UnsupportedSQLError
from .pseudonyms import Direction, Names, PseudonymStore
from .resolver import Statement

MONGODB = "mongodb"
SUFFIX = ".json"
QUERY_KEYS = ("db", "collection", "find", "projection", "sort", "skip", "limit", "aggregate")

COMPARISONS = {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin"}
LOGICAL = {"$and", "$or", "$nor"}
BSON_TYPES = {
    "double", "string", "object", "array", "binData", "objectId", "bool", "date", "null", "regex",
    "javascript", "int", "timestamp", "long", "decimal", "minKey", "maxKey", "number",
}  # fmt: skip
SYSTEM_VARIABLES = {"ROOT", "CURRENT", "NOW", "CLUSTER_TIME", "REMOVE", "DESCEND", "PRUNE", "KEEP"}
# Named arguments that hold a vetted technical value rather than an expression.
TECHNICAL = {
    "format": "format",
    "unit": "unit",
    "timezone": "zone",
    "options": "flags",
    "startOfWeek": "unit",
}
# Expression operators with positional or named expression arguments.
OPERATORS = set(
    """abs add allElementsTrue and anyElementTrue arrayElemAt arrayToObject avg ceil cmp concat concatArrays
    cond convert dateAdd dateDiff dateFromParts dateFromString dateSubtract dateToParts dateToString dateTrunc
    dayOfMonth dayOfWeek dayOfYear divide eq exp first floor gt gte hour ifNull in indexOfArray indexOfBytes
    indexOfCP isArray isNumber isoDayOfWeek isoWeek isoWeekYear last literal ln log log10 lt lte ltrim max
    mergeObjects millisecond min minute mod month multiply ne not objectToArray or pow range regexFind
    regexFindAll regexMatch replaceAll replaceOne reverseArray round rtrim second setDifference setEquals
    setIntersection setIsSubset setUnion size slice split sqrt stdDevPop stdDevSamp strcasecmp strLenBytes
    strLenCP substr substrBytes substrCP subtract sum switch toBool toDate toDecimal toDouble toInt toLong
    toLower toObjectId toString toUpper trim trunc type week year getField sortArray firstN lastN maxN minN
    isoWeek""".split()
)
SCOPED = {"$filter": "cond", "$map": "in", "$reduce": "in"}  # operators that bind `$$this`/`as`
ACCUMULATORS = {
    "$sum", "$avg", "$min", "$max", "$first", "$last", "$push", "$addToSet", "$count", "$stdDevPop",
    "$stdDevSamp", "$mergeObjects",
}  # fmt: skip
GRANULARITIES = {
    "R5",
    "R10",
    "R20",
    "R40",
    "R80",
    "1-2-5",
    "E6",
    "E12",
    "E24",
    "E48",
    "E96",
    "E192",
    "POWERSOF2",
}
WINDOW_OPERATORS = {
    "$rank", "$denseRank", "$documentNumber", "$shift", "$derivative", "$integral", "$expMovingAvg",
    "$covariancePop", "$covarianceSamp", "$locf", "$linearFill",
}  # fmt: skip
NAMED_ARGS = frozenset(
    """input date startDate endDate dateString if then else case to onError onNull amount binSize find
    replacement n sortBy year month day hour minute second millisecond iso8601 isoWeekYear isoWeek
    isoDayOfWeek initialValue in cond by limit default output N alpha inputs useLongestLength defaults
    field""".split()
)
SHAPED = {"$first", "$last", "$min", "$max", "$push", "$addToSet", "$arrayElemAt", "$ifNull", "$literal"}


@dataclass
class Node:
    """A field of the current document, keyed by the side being read."""

    out: str  # its name on the other side
    children: dict[str, Node] | None = None  # None: a scalar, or a value whose shape is unknown
    column: Column | None = None
    opaque: bool = False  # sub-fields cannot be resolved

    def copy(self) -> Node:
        kids = None if self.children is None else {k: v.copy() for k, v in self.children.items()}
        return Node(self.out, kids, self.column, self.opaque)


Shape = dict[str, Node]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_mongo(config: ShadowConfig, schema_real: str) -> bool:
    return any(s.real.lower() == schema_real.lower() and s.dialect == MONGODB for s in config.schemas)


def collection_shape(table: Table, forward: bool) -> Shape:
    """Tree of a collection's fields, keyed by real names going forward, fake names going back."""
    shape: Shape = {}
    for c in table.columns:
        real, fake = c.real.split("."), c.fake.split(".")
        keys, outs = (real, fake) if forward else (fake, real)
        level = shape
        for i, (k, o) in enumerate(zip(keys, outs, strict=True)):
            node = level.setdefault(k, Node(o))
            if i == len(keys) - 1:
                node.column = c
            else:
                if node.children is None:
                    node.children = {}
                level = node.children
    shape.setdefault("_id", Node("_id"))
    return shape


@dataclass
class _Walk:
    config: ShadowConfig
    direction: Direction
    store: PseudonymStore
    statement: Statement = field(default_factory=Statement)

    def __post_init__(self) -> None:
        self.names = Names(self.config, self.direction, self.store)
        self.forward = self.direction == "forward"
        self.db: tuple[str, str] | None = None  # (key, out) of the database
        self.variables: dict[str, Node] = {}
        self.last: tuple[str, str] | None = None

    # ---- names ---------------------------------------------------------------------------------
    def _side(self, real: str, fake: str) -> tuple[str, str]:
        return (real, fake) if self.forward else (fake, real)

    def collection(self, name: Any, db: Any = None) -> tuple[str, str, Shape, tuple[str, str] | None]:
        """Resolve a collection name: (its key side name, its other side name, its shape, its db)."""
        if not isinstance(name, str) or (db is not None and not isinstance(db, str)):
            raise UnsupportedSQLError("a collection name must be a string")
        found = []
        for s in self.config.schemas:
            if s.dialect != MONGODB:
                continue
            s_key, s_out = self._side(s.real, s.fake)
            want = db if db is not None else (self.db[0] if self.db else None)
            if want is not None and s_key != want:
                continue
            for t in s.tables:
                t_key, t_out = self._side(t.real, t.fake)
                if t_key == name:
                    found.append((t_out, (s_key, s_out), t, s))
        if len(found) != 1:
            what = "is unknown" if not found else "exists in several databases, set `db`"
            if self.forward:
                raise UnknownIdentifierError(f"a collection {what}")
            names = [t.fake for s in self.config.schemas if s.dialect == MONGODB for t in s.tables]
            close = difflib.get_close_matches(name, names, n=1, cutoff=0.6) if not found else []
            hint = f"; did you mean {close[0]!r}?" if close else ""
            raise UnknownIdentifierError(f"a collection {what}: {name!r}{hint}")
        out, schema, table, s = found[0]
        self.last = (s.real.lower(), table.real.lower())
        self.statement.reads.add(self.last)
        return name, out, collection_shape(table, self.forward), schema

    def new_name(self, name: str) -> str:
        return ".".join(self.names.alias(part, quoted=True) for part in name.split("."))

    # ---- field paths ---------------------------------------------------------------------------
    def path(self, shape: Shape, path: str) -> tuple[str, Node | None]:
        """Translate a dotted path; array indexes pass through."""
        if not path or path.startswith("$"):
            raise UnsupportedSQLError("invalid field path")
        out, node, level = [], None, shape
        for part in path.split("."):
            if part.isdigit() and node is not None:
                out.append(part)
                continue
            if level is None:
                if node is not None and node.opaque:
                    out.append(self.names.alias(part, quoted=True))
                    continue
                raise UnknownIdentifierError(self._unknown(path))
            node = level.get(part)
            if node is None:
                raise UnknownIdentifierError(self._unknown(path, part, level))
            out.append(node.out)
            level = node.children
        return ".".join(out), node

    def _unknown(self, path: str, part: str = "", level: Shape | None = None) -> str:
        if self.forward:
            return "a field is not in the mapping"
        # Only on the agent's side: the close names offered are fake ones it may already see.
        close = difflib.get_close_matches(part, list(level or {}), n=1, cutoff=0.6) if part else []
        return f"field {path!r} is not in the mapping" + (f"; did you mean {close[0]!r}?" if close else "")

    def define(self, shape: Shape, name: str, node: Node) -> str:
        """Add or replace a (possibly dotted) field of the current document; returns its name."""
        parts = name.split(".")
        level, out = shape, []
        for i, part in enumerate(parts):
            existing = level.get(part)
            target = existing.out if existing is not None else self.names.alias(part, quoted=True)
            out.append(target)
            if i == len(parts) - 1:
                node.out = target
                level[part] = node
            else:
                if existing is None:
                    existing = level[part] = Node(target, {})
                if existing.children is None:
                    existing.children = {}
                level = existing.children
        return ".".join(out)

    # ---- values --------------------------------------------------------------------------------
    def value(self, v: Any, node: Node | None) -> Any:
        """A value compared with a field: business data, pseudonymised."""
        if isinstance(v, str):
            values = node.column.values if node is not None and node.column is not None else None
            return self.names.literal(v, values)
        if _is_number(v):
            fake = self.names.number(repr(v) if isinstance(v, float) else str(v))
            return int(fake) if isinstance(v, int) else float(fake)
        if isinstance(v, list):
            return [self.value(x, node) for x in v]
        if isinstance(v, dict):
            if any(k.startswith("$") for k in v):
                raise UnsupportedSQLError("operators are not allowed inside a value")
            kids = node.children if node is not None else None
            out = {}
            for k, x in v.items():
                name, child = self.path(kids or {}, k) if kids is not None else (self.new_name(k), None)
                out[name] = self.value(x, child)
            return out
        return v

    # ---- query filters -------------------------------------------------------------------------
    def filter(self, shape: Shape, doc: Any) -> dict:
        if not isinstance(doc, dict):
            raise UnsupportedSQLError("a filter must be a document")
        out: dict = {}
        for key, v in doc.items():
            if key in LOGICAL:
                if not isinstance(v, list) or not v:
                    raise UnsupportedSQLError(f"{key} needs a non-empty list")
                out[key] = [self.filter(shape, x) for x in v]
            elif key == "$expr":
                out[key] = self.expr(shape, v)
            elif key == "$comment":
                out[key] = self.names.literal(v, None) if isinstance(v, str) else self.value(v, None)
            elif key.startswith("$"):
                raise UnsupportedSQLError(
                    "unsupported query operator" + (f" {key}" if not self.forward else "")
                )
            else:
                name, node = self.path(shape, key)
                out[name] = self.condition(node, v)
        return out

    def condition(self, node: Node | None, v: Any) -> Any:
        if not (isinstance(v, dict) and v and all(k.startswith("$") for k in v)):
            return self.value(v, node)
        out: dict = {}
        for op, arg in v.items():
            if op in COMPARISONS or op == "$all":
                out[op] = self.value(arg, node)
            elif op == "$exists":
                out[op] = arg if arg in (0, 1, True, False) else self._bad(op)
            elif op == "$type":
                types = arg if isinstance(arg, list) else [arg]
                if not all(t in BSON_TYPES or (_is_number(t)) for t in types):
                    raise UnsupportedSQLError("unknown BSON type")
                out[op] = arg
            elif op in ("$size", "$mod"):
                if not (_is_number(arg) or (isinstance(arg, list) and all(_is_number(x) for x in arg))):
                    raise UnsupportedSQLError(f"{op} needs numbers")
                out[op] = arg
            elif op == "$regex":
                out[op] = self.value(arg, node) if isinstance(arg, str) else self._bad(op)
            elif op == "$options":
                out[op] = self.names.technical(arg, "flags") if isinstance(arg, str) else self._bad(op)
            elif op == "$not":
                out[op] = self.condition(node, arg) if isinstance(arg, dict) else self.value(arg, node)
            elif op == "$elemMatch":
                kids = node.children if node is not None else None
                if kids is not None and isinstance(arg, dict) and not all(k.startswith("$") for k in arg):
                    out[op] = self.filter(kids, arg)
                else:
                    out[op] = self.condition(node, arg)
            else:
                self._bad(op)
        return out

    def _bad(self, op: str) -> Any:
        raise UnsupportedSQLError("unsupported operator" + (f" {op}" if not self.forward else ""))

    # ---- aggregation expressions ---------------------------------------------------------------
    def expr(self, shape: Shape, e: Any) -> Any:
        if isinstance(e, str):
            if e.startswith("$$"):
                return self.variable(shape, e[2:])
            if e.startswith("$"):
                return "$" + self.path(shape, e[1:])[0]
            return self.names.literal(e, None)
        if isinstance(e, list):
            return [self.expr(shape, x) for x in e]
        if not isinstance(e, dict):
            return e
        if len(e) == 1 and next(iter(e)).startswith("$"):
            op, arg = next(iter(e.items()))
            return {op: self.operator(shape, op, arg)}
        if any(k.startswith("$") for k in e):
            raise UnsupportedSQLError("an operator must be the only key of its document")
        return {self.new_name(k): self.expr(shape, v) for k, v in e.items()}

    def variable(self, shape: Shape, text: str) -> str:
        name, _, rest = text.partition(".")
        if name in SYSTEM_VARIABLES:
            if not rest:
                return "$$" + name
            if name not in ("ROOT", "CURRENT"):
                raise UnsupportedSQLError("this variable has no fields")
            return f"$${name}." + self.path(shape, rest)[0]
        node = self.variables.get(name)
        if node is None:
            raise UnknownIdentifierError("an undefined variable is used")
        out = "$$" + node.out
        if rest:
            out += (
                "." + self.path(node.children or {}, rest)[0] if node.children else "." + self.new_name(rest)
            )
        return out

    def _compared(self, shape: Shape, args: list) -> list:
        """`{$eq: ["$status", "paid"]}`: literals take the field's values."""
        node = None
        for a in args:
            if isinstance(a, str) and a.startswith("$") and not a.startswith("$$"):
                node = self.path(shape, a[1:])[1]
        return [
            self.value(a, node) if (isinstance(a, str) and not a.startswith("$")) or _is_number(a) else
            self.expr(shape, a)
            for a in args
        ]  # fmt: skip

    def operator(self, shape: Shape, op: str, arg: Any) -> Any:
        if op in COMPARISONS and isinstance(arg, list):
            if op in ("$in", "$nin") or len(arg) == 2 and op != "$in":
                if op == "$in" and len(arg) == 2 and isinstance(arg[1], list):
                    return [self.expr(shape, arg[0]), self._compared(shape, [arg[0], *arg[1]])[1:]]
                return self._compared(shape, arg)
        if op in ("$literal",):
            return self.value(arg, None)
        if op in SCOPED:
            return self.scoped(shape, op, arg)
        if op == "$let":
            return self.let(shape, arg)
        if op == "$getField":
            if isinstance(arg, str):
                return self.path(shape, arg)[0]
            if isinstance(arg, dict) and isinstance(arg.get("field"), str):
                rest = {k: self.expr(shape, v) for k, v in arg.items() if k != "field"}
                return {"field": self.path(shape, arg["field"])[0], **rest}
            self._bad(op)
        if op in ("$regexMatch", "$regexFind", "$regexFindAll") and isinstance(arg, dict):
            out = {}
            for k, v in arg.items():
                if k == "regex" and isinstance(v, str):
                    out[k] = self.names.literal(v, None)
                elif k == "options":
                    out[k] = self.names.technical(v, "flags")
                elif k == "input":
                    out[k] = self.expr(shape, v)
                else:
                    self._bad(op)
            return out
        if op == "$switch" and isinstance(arg, dict):
            out = {}
            for k, v in arg.items():
                if k == "branches" and isinstance(v, list):
                    out[k] = [self._named(shape, b, {"case", "then"}) for b in v]
                elif k == "default":
                    out[k] = self.expr(shape, v)
                else:
                    self._bad(op)
            return out
        if op[1:] not in OPERATORS and op not in ACCUMULATORS:
            self._bad(op)
        if isinstance(arg, dict) and arg and not any(k.startswith("$") for k in arg):
            return self._named(shape, arg, None)
        return self.expr(shape, arg)

    def _named(self, shape: Shape, arg: Any, allowed: set[str] | None) -> dict:
        if not isinstance(arg, dict) or (allowed is not None and not set(arg) <= allowed):
            raise UnsupportedSQLError("unexpected operator arguments")
        out = {}
        for k, v in arg.items():
            if k == "to" and v in BSON_TYPES:
                out[k] = v
            elif k in TECHNICAL and isinstance(v, str) and not v.startswith("$"):
                out[k] = self.names.technical(v, TECHNICAL[k])
            elif k in NAMED_ARGS:
                out[k] = self.expr(shape, v)
            else:
                raise UnsupportedSQLError(
                    "unexpected operator argument" + (f" {k}" if not self.forward else "")
                )
        return out

    def _bind(self, name: Any, node: Node) -> tuple[str, Node | None]:
        if not isinstance(name, str):
            raise UnsupportedSQLError("a variable name must be a string")
        previous = self.variables.get(name)
        node.out = self.names.alias(name, quoted=True)
        self.variables[name] = node
        return node.out, previous

    def _unbind(self, name: str, previous: Node | None) -> None:
        if previous is None:
            self.variables.pop(name, None)
        else:
            self.variables[name] = previous

    def scoped(self, shape: Shape, op: str, arg: Any) -> dict:
        if not isinstance(arg, dict) or "input" not in arg:
            self._bad(op)
        body = SCOPED[op]
        out: dict = {}
        element = self.shape_of(shape, arg["input"])
        bound = []
        for k, v in arg.items():
            if k == "as":
                continue
            if k == body:
                continue
            out[k] = self.expr(shape, v)
        names = [arg["as"]] if "as" in arg else (["this", "value"] if op == "$reduce" else ["this"])
        for i, n in enumerate(names):
            if n in SYSTEM_VARIABLES or (n in ("this", "value") and "as" not in arg):
                self.variables[n] = Node(n, element if i == 0 else None, opaque=element is None)
                bound.append((n, None, True))
            else:
                alias, previous = self._bind(n, Node("", element, opaque=element is None))
                if "as" in arg:
                    out["as"] = alias
                bound.append((n, previous, False))
        if body in arg:
            out[body] = self.expr(shape, arg[body])
        for n, previous, _ in bound:
            self._unbind(n, previous)
        return out

    def let(self, shape: Shape, arg: Any) -> dict:
        if not isinstance(arg, dict) or set(arg) != {"vars", "in"} or not isinstance(arg["vars"], dict):
            self._bad("$let")
        values = {k: self.expr(shape, v) for k, v in arg["vars"].items()}
        bound, out_vars = [], {}
        for k, v in arg["vars"].items():
            alias, previous = self._bind(k, Node("", self.shape_of(shape, v), opaque=True))
            out_vars[alias] = values[k]
            bound.append((k, previous))
        body = self.expr(shape, arg["in"])
        for k, previous in bound:
            self._unbind(k, previous)
        return {"vars": out_vars, "in": body}

    def shape_of(self, shape: Shape, e: Any) -> Shape | None:
        """Fields of the value an expression yields, when they are known."""
        if isinstance(e, str) and e in ("$$ROOT", "$$CURRENT"):
            return {k: v.copy() for k, v in shape.items()}
        if isinstance(e, str) and e.startswith("$") and not e.startswith("$$"):
            try:
                node = self.path(shape, e[1:])[1]
            except UnknownIdentifierError:
                return None
            return None if node is None or node.children is None else {
                k: v.copy() for k, v in node.children.items()
            }  # fmt: skip
        if isinstance(e, dict) and len(e) == 1 and next(iter(e)) in SHAPED:
            arg = next(iter(e.values()))
            return self.shape_of(shape, arg[0] if isinstance(arg, list) and arg else arg)
        if isinstance(e, dict) and e and not any(k.startswith("$") for k in e):
            out: Shape = {}
            for k, v in e.items():
                out[k] = Node(self.new_name(k), self.shape_of(shape, v))
            return out
        return None

    def node_for(self, shape: Shape, e: Any) -> Node:
        if isinstance(e, str) and e.startswith("$") and not e.startswith("$$"):
            try:
                found = self.path(shape, e[1:])[1]
            except UnknownIdentifierError:
                found = None
            if found is not None:
                copy = found.copy()
                return Node("", copy.children, copy.column)
        kids = self.shape_of(shape, e)
        return Node("", kids, opaque=kids is None)

    # ---- pipeline ------------------------------------------------------------------------------
    def pipeline(self, shape: Shape, stages: Any) -> tuple[list, Shape]:
        if not isinstance(stages, list):
            raise UnsupportedSQLError("a pipeline must be a list of stages")
        out = []
        for stage in stages:
            if not isinstance(stage, dict) or len(stage) != 1:
                raise UnsupportedSQLError("a stage must be a document with one key")
            name, arg = next(iter(stage.items()))
            handler = getattr(self, "stage_" + name.lstrip("$"), None) if name.startswith("$") else None
            if handler is None:
                raise UnsupportedSQLError("unsupported stage" + (f" {name}" if not self.forward else ""))
            translated, shape = handler(shape, arg)
            out.append({name: translated})
        return out, shape

    def stage_match(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        return self.filter(shape, arg), shape

    def _limit(self, arg: Any) -> Any:
        if not isinstance(arg, int) or isinstance(arg, bool) or arg < 0:
            raise UnsupportedSQLError("a limit must be a non-negative integer")
        return arg

    def stage_limit(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        return self._limit(arg), shape

    stage_skip = stage_limit

    def stage_sample(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, dict) or set(arg) != {"size"}:
            raise UnsupportedSQLError("$sample needs {size}")
        return {"size": self._limit(arg["size"])}, shape

    def sort(self, shape: Shape, arg: Any) -> dict:
        if not isinstance(arg, dict) or not arg:
            raise UnsupportedSQLError("a sort must be a non-empty document")
        out = {}
        for k, v in arg.items():
            if v not in (1, -1) and v != {"$meta": "textScore"}:
                raise UnsupportedSQLError("a sort order is 1, -1 or {$meta: textScore}")
            out[self.path(shape, k)[0]] = v
        return out

    def stage_sort(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        return self.sort(shape, arg), shape

    def projection(self, shape: Shape, arg: Any) -> tuple[dict, Shape]:
        if not isinstance(arg, dict) or not arg:
            raise UnsupportedSQLError("a projection must be a non-empty document")
        flags = [v for k, v in arg.items() if v in (0, 1, True, False) and k != "_id"]
        excluding = bool(flags) and not any(flags)
        out: dict = {}
        result: Shape = {k: v.copy() for k, v in shape.items()} if excluding else {}
        if not excluding and arg.get("_id", 1) not in (0, False) and "_id" in shape:
            result["_id"] = shape["_id"].copy()
        for k, v in arg.items():
            if v in (0, 1, True, False):
                name, node = self.path(shape, k)
                out[name] = v
                if excluding or v in (0, False):
                    self._drop(result, k)
                else:
                    self.define(result, k, (node or Node("")).copy())
            else:
                node = self.node_for(shape, v)
                value = self.expr(shape, v)
                out[self.define(result, k, node)] = value
        return out, result

    def _drop(self, shape: Shape, path: str) -> None:
        parts = path.split(".")
        level: Shape | None = shape
        for part in parts[:-1]:
            node = level.get(part) if level is not None else None
            level = node.children if node is not None else None
        if level is not None:
            level.pop(parts[-1], None)

    def stage_project(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        return self.projection(shape, arg)

    def stage_addFields(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        if not isinstance(arg, dict) or not arg:
            raise UnsupportedSQLError("$addFields needs a document")
        result = {k: v.copy() for k, v in shape.items()}
        out = {}
        for k, v in arg.items():
            node = self.node_for(shape, v)
            value = self.expr(shape, v)
            out[self.define(result, k, node)] = value
        return out, result

    stage_set = stage_addFields

    def stage_unset(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        names = [arg] if isinstance(arg, str) else arg
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise UnsupportedSQLError("$unset needs field names")
        result = {k: v.copy() for k, v in shape.items()}
        out = [self.path(shape, n)[0] for n in names]
        for n in names:
            self._drop(result, n)
        return (out[0] if isinstance(arg, str) else out), result

    def stage_group(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, dict) or "_id" not in arg:
            raise UnsupportedSQLError("$group needs an _id")
        result: Shape = {"_id": Node("_id", self.shape_of(shape, arg["_id"]))}
        out = {"_id": self.expr(shape, arg["_id"])}
        for k, v in arg.items():
            if k == "_id":
                continue
            if not (isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ACCUMULATORS):
                raise UnsupportedSQLError("each $group field needs one accumulator")
            node = Node("", self.shape_of(shape, v))
            out[self.define(result, k, node)] = self.expr(shape, v)
        return out, result

    def stage_count(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, str):
            raise UnsupportedSQLError("$count needs a field name")
        result: Shape = {}
        return self.define(result, arg, Node("")), result

    def stage_sortByCount(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        result: Shape = {"_id": Node("_id", self.shape_of(shape, arg)), "count": Node("count")}
        return self.expr(shape, arg), result

    def stage_unwind(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if isinstance(arg, str):
            return self.expr(shape, arg), shape
        if not isinstance(arg, dict) or not isinstance(arg.get("path"), str):
            raise UnsupportedSQLError("$unwind needs a path")
        result = {k: v.copy() for k, v in shape.items()}
        out = {}
        for k, v in arg.items():
            if k == "path":
                out[k] = self.expr(shape, v)
            elif k == "includeArrayIndex" and isinstance(v, str):
                out[k] = self.define(result, v, Node(""))
            elif k == "preserveNullAndEmptyArrays" and isinstance(v, bool):
                out[k] = v
            else:
                raise UnsupportedSQLError("unexpected $unwind option")
        return out, result

    def stage_lookup(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, dict) or "from" not in arg or not isinstance(arg.get("as"), str):
            raise UnsupportedSQLError("$lookup needs from and as")
        _, coll_out, foreign, _ = self.collection(arg["from"])
        out: dict = {"from": coll_out}
        bound = []
        for k, v in arg.items():
            if k == "localField":
                out[k] = self.path(shape, v)[0] if isinstance(v, str) else self._bad("$lookup")
            elif k == "foreignField":
                out[k] = self.path(foreign, v)[0] if isinstance(v, str) else self._bad("$lookup")
            elif k == "let":
                if not isinstance(v, dict):
                    self._bad("$lookup")
                values = {n: self.expr(shape, x) for n, x in v.items()}
                out[k] = {}
                for n, x in v.items():
                    alias, previous = self._bind(n, self.node_for(shape, x))
                    out[k][alias] = values[n]
                    bound.append((n, previous))
        if "pipeline" in arg:
            out["pipeline"], foreign = self.pipeline(foreign, arg["pipeline"])
        for n, previous in bound:
            self._unbind(n, previous)
        extra = set(arg) - {"from", "localField", "foreignField", "let", "pipeline", "as"}
        if extra:
            self._bad("$lookup")
        result = {k: v.copy() for k, v in shape.items()}
        out["as"] = self.define(result, arg["as"], Node("", foreign))
        return {k: out[k] for k in arg}, result

    def _accumulators(self, shape: Shape, arg: Any, result: Shape) -> dict:
        if not isinstance(arg, dict):
            raise UnsupportedSQLError("output needs accumulators")
        out = {}
        for k, v in arg.items():
            if not (isinstance(v, dict) and len(v) == 1 and next(iter(v)) in ACCUMULATORS):
                raise UnsupportedSQLError("each output field needs one accumulator")
            node = Node("", self.shape_of(shape, v))
            out[self.define(result, k, node)] = self.expr(shape, v)
        return out

    def _group_value(self, shape: Shape, e: Any) -> Node | None:
        if isinstance(e, str) and e.startswith("$") and not e.startswith("$$"):
            return self.path(shape, e[1:])[1]
        return None

    def stage_bucket(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, dict) or not {"groupBy", "boundaries"} <= set(arg):
            raise UnsupportedSQLError("$bucket needs groupBy and boundaries")
        if not set(arg) <= {"groupBy", "boundaries", "default", "output"} or not isinstance(
            arg["boundaries"], list
        ):
            self._bad("$bucket")
        node = self._group_value(shape, arg["groupBy"])
        result: Shape = {"_id": Node("_id")}
        out: dict = {}
        for k, v in arg.items():
            if k == "groupBy":
                out[k] = self.expr(shape, v)
            elif k in ("boundaries", "default"):
                out[k] = self.value(v, node)
            else:
                out[k] = self._accumulators(shape, v, result)
        if "output" not in arg:
            result["count"] = Node("count")
        return out, result

    def stage_bucketAuto(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        if not isinstance(arg, dict) or not {"groupBy", "buckets"} <= set(arg):
            raise UnsupportedSQLError("$bucketAuto needs groupBy and buckets")
        result: Shape = {"_id": Node("_id", {"min": Node("min"), "max": Node("max")})}
        out: dict = {}
        for k, v in arg.items():
            if k == "groupBy":
                out[k] = self.expr(shape, v)
            elif k == "buckets":
                out[k] = self._limit(v)
            elif k == "granularity" and v in GRANULARITIES:
                out[k] = v
            elif k == "output":
                out[k] = self._accumulators(shape, v, result)
            else:
                self._bad("$bucketAuto")
        if "output" not in arg:
            result["count"] = Node("count")
        return out, result

    def stage_graphLookup(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        need = {"from", "startWith", "connectFromField", "connectToField", "as"}
        if not isinstance(arg, dict) or not need <= set(arg) or not isinstance(arg["as"], str):
            raise UnsupportedSQLError("$graphLookup needs " + ", ".join(sorted(need)))
        _, coll_out, foreign, _ = self.collection(arg["from"])
        out: dict = {}
        for k, v in arg.items():
            if k == "from":
                out[k] = coll_out
            elif k == "startWith":
                out[k] = self.expr(shape, v)
            elif k in ("connectFromField", "connectToField"):
                out[k] = self.path(foreign, v)[0] if isinstance(v, str) else self._bad("$graphLookup")
            elif k == "maxDepth":
                out[k] = self._limit(v)
            elif k == "restrictSearchWithMatch":
                out[k] = self.filter(foreign, v)
            elif k not in ("as", "depthField"):
                self._bad("$graphLookup")
        if "depthField" in arg:
            if not isinstance(arg["depthField"], str):
                self._bad("$graphLookup")
            out["depthField"] = self.define(foreign, arg["depthField"], Node(""))
        result = {k: v.copy() for k, v in shape.items()}
        out["as"] = self.define(result, arg["as"], Node("", foreign))
        return {k: out[k] for k in arg}, result

    def _window(self, arg: Any) -> dict:
        if not isinstance(arg, dict) or not set(arg) <= {"documents", "range", "unit"}:
            raise UnsupportedSQLError("a window has documents, range or unit")
        out = {}
        for k, v in arg.items():
            if k == "unit":
                out[k] = self.names.technical(v, "unit") if isinstance(v, str) else self._bad("window")
            elif (
                isinstance(v, list)
                and len(v) == 2
                and all(b in ("unbounded", "current") or _is_number(b) for b in v)
            ):
                out[k] = v
            else:
                raise UnsupportedSQLError("window bounds are numbers, unbounded or current")
        return out

    def stage_setWindowFields(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        if not isinstance(arg, dict) or "output" not in arg or not isinstance(arg["output"], dict):
            raise UnsupportedSQLError("$setWindowFields needs output")
        result = {k: v.copy() for k, v in shape.items()}
        out: dict = {}
        for k, v in arg.items():
            if k == "partitionBy":
                out[k] = self.expr(shape, v)
            elif k == "sortBy":
                out[k] = self.sort(shape, v)
            elif k == "output":
                fields = {}
                for name, spec in v.items():
                    ops = [o for o in spec if o != "window"] if isinstance(spec, dict) else []
                    if len(ops) != 1 or (ops[0] not in ACCUMULATORS and ops[0] not in WINDOW_OPERATORS):
                        raise UnsupportedSQLError("each window field needs one window operator")
                    op = ops[0]
                    value: dict = {}
                    for key, x in spec.items():
                        if key == "window":
                            value[key] = self._window(x)
                        elif op in ("$rank", "$denseRank", "$documentNumber", "$locf", "$linearFill"):
                            value[key] = {} if x == {} else self.expr(shape, x)
                        else:
                            value[key] = (
                                self.operator(shape, op, x)
                                if op in ACCUMULATORS
                                else self._named(
                                    shape, x, {"input", "output", "by", "default", "unit", "N", "alpha"}
                                )
                                if isinstance(x, dict)
                                else self.expr(shape, x)
                            )
                    fields[self.define(result, name, Node(""))] = value
                out[k] = fields
            else:
                self._bad("$setWindowFields")
        return out, result

    def stage_replaceRoot(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        if not isinstance(arg, dict) or set(arg) != {"newRoot"}:
            raise UnsupportedSQLError("$replaceRoot needs newRoot")
        value, result = self.stage_replaceWith(shape, arg["newRoot"])
        return {"newRoot": value}, result

    def stage_replaceWith(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:  # noqa: N802
        result = self.shape_of(shape, arg)
        if result is None:
            raise UnsupportedSQLError("the new root must be a known sub-document")
        return self.expr(shape, arg), result

    def stage_facet(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if not isinstance(arg, dict) or not arg:
            raise UnsupportedSQLError("$facet needs pipelines")
        out, result = {}, {}
        for k, v in arg.items():
            translated, sub = self.pipeline({n: x.copy() for n, x in shape.items()}, v)
            out[self.define(result, k, Node("", sub))] = translated
        return out, result

    def _target(self, arg: Any) -> Any:
        if isinstance(arg, str):
            return self._output(arg, None)
        if isinstance(arg, dict) and set(arg) == {"db", "coll"}:
            db, coll = self._output(arg["coll"], arg["db"])
            return {"db": db, "coll": coll}
        raise UnsupportedSQLError("an output needs a collection name or {db, coll}")

    def _output(self, name: Any, db: Any) -> Any:
        reads = set(self.statement.reads)
        try:
            _, out, _, schema = self.collection(name, db)
            self.statement.target = self.last
            self.statement.reads = reads
        except UnknownIdentifierError:
            if not isinstance(name, str) or (db is not None and not isinstance(db, str)):
                raise
            out, schema = self.new_name(name), (db, self.new_name(db)) if db is not None else None
        return out if db is None else (schema[1] if schema else db, out)

    def stage_out(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        return self._target(arg), {}

    def stage_merge(self, shape: Shape, arg: Any) -> tuple[Any, Shape]:
        if isinstance(arg, str):
            return self._target(arg), {}
        if not isinstance(arg, dict) or "into" not in arg:
            raise UnsupportedSQLError("$merge needs into")
        out = {}
        for k, v in arg.items():
            if k == "into":
                out[k] = self._target(v)
            elif k == "on":
                names = [v] if isinstance(v, str) else v
                done = [self.path(shape, n)[0] for n in names]
                out[k] = done[0] if isinstance(v, str) else done
            elif k in ("whenMatched", "whenNotMatched") and isinstance(v, str):
                if v not in ("replace", "keepExisting", "merge", "fail", "insert", "discard"):
                    self._bad("$merge")
                out[k] = v
            else:
                self._bad("$merge")
        return out, {}

    # ---- whole query ---------------------------------------------------------------------------
    def query(self, doc: Any) -> dict:
        if not isinstance(doc, dict) or "collection" not in doc:
            raise UnsupportedSQLError("a MongoDB query file needs a `collection` key")
        unknown = set(doc) - set(QUERY_KEYS)
        if unknown:
            raise UnsupportedSQLError(
                "unexpected keys in the query file" + (f": {sorted(unknown)}" if not self.forward else "")
            )
        if ("find" in doc) == ("aggregate" in doc):
            raise UnsupportedSQLError("a query file has either `find` or `aggregate`")
        if "aggregate" in doc and set(doc) & {"projection", "sort", "skip", "limit"}:
            raise UnsupportedSQLError("projection, sort, skip and limit belong to `find` queries")
        _, coll_out, shape, schema = self.collection(doc["collection"], doc.get("db"))
        self.db = schema
        out: dict = {}
        for key, v in doc.items():
            if key == "db":
                out[key] = schema[1] if schema else v
            elif key == "collection":
                out[key] = coll_out
            elif key == "find":
                out[key] = self.filter(shape, v)
            elif key == "sort":
                out[key] = self.sort(shape, v)
            elif key in ("skip", "limit"):
                out[key] = self._limit(v)
            elif key == "aggregate":
                out[key] = self.pipeline(shape, v)[0]
        if "projection" in doc:
            out["projection"] = self.projection(shape, doc["projection"])[0]
            out = {k: out[k] for k in doc}
        return out


def _load(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as e:
        raise UnsupportedSQLError(f"invalid JSON at line {e.lineno}, column {e.colno}") from None  # type: ignore[attr-defined]


def render(doc: Any) -> str:
    return json.dumps(doc, indent=2, ensure_ascii=False) + "\n"


class MongoRewriter:
    """Same interface as `Rewriter`, for MongoDB query files."""

    suffix = SUFFIX

    def __init__(self, config: ShadowConfig, store: PseudonymStore, siblings: dict) -> None:
        self.config, self.store, self._siblings = config, store, siblings
        self._guard = LeakGuard(config)

    @property
    def dialect(self) -> str:
        return MONGODB

    def using(self, dialect: str | None) -> Any:
        return self._siblings[self.config.real_dialect].using(dialect) if dialect else self

    def _scratch(self) -> PseudonymStore:
        return PseudonymStore(None, dict(self.store.aliases), dict(self.store.literals))

    def _walk(self, doc: Any, direction: Direction, store: PseudonymStore) -> tuple[dict, Statement]:
        walk = _Walk(self.config, direction, store)
        return walk.query(doc), walk.statement

    def analyze(self, text: str, side: str) -> list[Statement]:
        direction: Direction = "forward" if side == "real" else "reverse"
        return [self._walk(_load(text), direction, self._scratch())[1]]

    def forward(self, text: str) -> str:
        source = _load(text)
        fake, _ = self._walk(source, "forward", self.store)
        back, _ = self._walk(json.loads(render(fake)), "reverse", self._scratch())
        if render(back) != render(source):
            raise UnsupportedSQLError("the query does not survive the round trip")
        out = render(fake)
        self._guard.enforce(self._guard.scan_text(out, "rewritten query"))
        return out

    def reverse(self, text: str) -> str:
        fake = _load(text)
        real, _ = self._walk(fake, "reverse", self.store)
        store = self._scratch()
        again, _ = self._walk(self._walk(json.loads(render(real)), "forward", store)[0], "reverse", store)
        if render(again) != render(real):
            raise UnsupportedSQLError("the query does not survive the round trip")
        return render(real)

    def normalize(self, text: str, side: str = "real") -> str:
        return render(_load(text))

    def file_name(self, stem: str) -> str:
        return Names(self.config, "forward", self.store).alias(stem)
