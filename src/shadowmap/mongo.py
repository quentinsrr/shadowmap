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

import json
from dataclasses import dataclass
from typing import Any

from .config import ShadowConfig
from .env_guard import LeakGuard
from .errors import UnknownIdentifierError, UnsupportedSQLError
from .mongo_expr import (
    ACCUMULATORS,
    GRANULARITIES,
    MONGODB,
    QUERY_KEYS,
    SUFFIX,
    WINDOW_OPERATORS,
    Node,
    Shape,
    _Core,
    _is_number,
)
from .pseudonyms import Direction, Names, PseudonymStore
from .resolver import Statement


@dataclass
class _Walk(_Core):
    """One query: `_Core` plus the pipeline stages and the query document."""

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
