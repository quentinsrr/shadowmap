"""MongoDB query vocabulary and the walk of names, paths, values and expressions.

`mongo._Walk` adds the pipeline stages on top of `_Core`; `mongo.MongoRewriter` is the public entry point.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass, field
from typing import Any

from .config import Column, ShadowConfig, Table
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
class _Core:
    """Names, paths, values and expressions of one query, walked with the shape of the current document.

    The pipeline stages are in `mongo._Walk`, which extends this class.
    """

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
