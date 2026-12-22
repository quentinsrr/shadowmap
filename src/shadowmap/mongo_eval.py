"""A small MongoDB query engine over the mock collections (`mongo/<db>/<collection>.jsonl`).

It runs the common part of the query language on mock data only, so that the agent can test its queries
and review can execute them. Anything it does not implement raises `NotRunnable`: the query is then
checked on its structure only, never run with a guessed meaning.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import ShadowmapError

MAX_DOCUMENTS = 200_000


class NotRunnable(ShadowmapError):
    """The query uses a feature this engine does not implement."""


class QueryError(ShadowmapError):
    """The query is wrong (MongoDB would reject it too)."""


_MISSING = object()


def get(doc: Any, path: str) -> Any:
    """Value at a dotted path; arrays of documents are traversed like MongoDB does."""
    value = doc
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part, _MISSING)
        elif isinstance(value, list):
            if part.isdigit():
                value = value[int(part)] if int(part) < len(value) else _MISSING
            else:
                found = [get(v, part) for v in value if isinstance(v, dict)]
                value = [v for v in found if v is not _MISSING]
        else:
            return _MISSING
        if value is _MISSING:
            return _MISSING
    return value


def _set(doc: dict, path: str, value: Any) -> None:
    *parents, leaf = path.split(".")
    for p in parents:
        doc = doc.setdefault(p, {})
        if not isinstance(doc, dict):
            raise NotRunnable("setting a field inside a non-document")
    doc[leaf] = value


def _unset(doc: dict, path: str) -> None:
    *parents, leaf = path.split(".")
    for p in parents:
        doc = doc.get(p)
        if not isinstance(doc, dict):
            return
    doc.pop(leaf, None)


# ---- ordering (BSON comparison order, simplified) --------------------------------------------------
_RANK = {type(None): 1, int: 2, float: 2, str: 3, dict: 4, list: 5, bool: 8}


def _key(value: Any) -> tuple:
    if value is _MISSING or value is None:
        return (1, 0)
    if isinstance(value, bool):
        return (8, value)
    if isinstance(value, (int, float)):
        return (2, value)
    if isinstance(value, str):
        return (3, value)
    if isinstance(value, dict):
        return (4, tuple((k, _key(v)) for k, v in value.items()))
    if isinstance(value, list):
        return (5, tuple(_key(v) for v in value))
    raise NotRunnable("unsupported value type")


def _cmp(a: Any, b: Any) -> int:
    ka, kb = _key(a), _key(b)
    return (ka > kb) - (ka < kb)


def _comparable(a: Any, b: Any) -> bool:
    """Range operators only compare values of the same kind."""
    return _key(a)[0] == _key(b)[0]


# ---- query filters --------------------------------------------------------------------------------
def matches(doc: Any, query: dict, root: Any = None) -> bool:
    root = doc if root is None else root
    for key, cond in query.items():
        if key == "$and":
            ok = all(matches(doc, q, root) for q in cond)
        elif key == "$or":
            ok = any(matches(doc, q, root) for q in cond)
        elif key == "$nor":
            ok = not any(matches(doc, q, root) for q in cond)
        elif key == "$expr":
            ok = _truthy(evaluate(cond, doc, {}))
        elif key == "$comment":
            ok = True
        elif key.startswith("$"):
            raise NotRunnable(f"query operator {key}")
        else:
            ok = _field_matches(get(doc, key), cond)
        if not ok:
            return False
    return True


def _candidates(value: Any) -> list[Any]:
    """A field matches if its value, or one element of its array, matches."""
    if isinstance(value, list):
        return [value, *value]
    return [value]


def _field_matches(value: Any, cond: Any) -> bool:
    if isinstance(cond, dict) and cond and all(k.startswith("$") for k in cond):
        return all(_operator_matches(value, op, arg, cond) for op, arg in cond.items())
    return _equals(value, cond)


def _equals(value: Any, target: Any) -> bool:
    if target is None:
        return value is _MISSING or value is None or (isinstance(value, list) and None in value)
    return any(v is not _MISSING and _cmp(v, target) == 0 for v in _candidates(value))


def _operator_matches(value: Any, op: str, arg: Any, cond: dict) -> bool:
    candidates = [v for v in _candidates(value) if v is not _MISSING]
    if op == "$eq":
        return _equals(value, arg)
    if op == "$ne":
        return not _equals(value, arg)
    if op in ("$gt", "$gte", "$lt", "$lte"):
        allowed = {"$gt": (1,), "$gte": (0, 1), "$lt": (-1,), "$lte": (-1, 0)}[op]
        return any(_comparable(v, arg) and _cmp(v, arg) in allowed for v in candidates)
    if op == "$in":
        return any(_equals(value, a) for a in arg)
    if op == "$nin":
        return not any(_equals(value, a) for a in arg)
    if op == "$exists":
        return (value is not _MISSING) == bool(arg)
    if op == "$all":
        return isinstance(value, list) and all(_equals(value, a) for a in arg)
    if op == "$size":
        return isinstance(value, list) and len(value) == arg
    if op == "$not":
        return not _field_matches(value, arg)
    if op == "$regex":
        flags = _flags(cond.get("$options", ""))
        return any(isinstance(v, str) and re.search(arg, v, flags) for v in candidates)
    if op == "$options":
        return True
    if op == "$elemMatch":
        if not isinstance(value, list):
            return False
        operators = isinstance(arg, dict) and all(k.startswith("$") for k in arg)
        return any(
            _field_matches(v, arg) if operators else isinstance(v, dict) and matches(v, arg) for v in value
        )
    if op == "$mod":
        return any(isinstance(v, (int, float)) and v % arg[0] == arg[1] for v in candidates)
    if op == "$type":
        types = arg if isinstance(arg, list) else [arg]
        return any(_type_name(v) in types or (t == "number" and _type_name(v) in ("int", "double"))
                   for v in candidates for t in types)  # fmt: skip
    raise NotRunnable(f"query operator {op}")


def _flags(options: str) -> int:
    out = 0
    for f in options:
        out |= {"i": re.I, "m": re.M, "s": re.S, "x": re.X}.get(f, 0)
    return out


def _type_name(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "double"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "array"
    return "object"


# ---- aggregation expressions ----------------------------------------------------------------------
def _truthy(v: Any) -> bool:
    return not (v is None or v is _MISSING or v is False or (isinstance(v, (int, float)) and v == 0))


def _num(v: Any) -> float | int | None:
    if v is None or v is _MISSING:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise QueryError("an arithmetic operator got a non-number")
    return v


def _date(v: Any) -> datetime | None:
    if v is None or v is _MISSING:
        return None
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            pass
    raise QueryError("a date operator got a non-date")


def _arith(fn: Callable[..., Any]) -> Callable[[list], Any]:
    def run(args: list) -> Any:
        values = [_num(a) for a in args]
        return None if any(v is None for v in values) else fn(*values)

    return run


def _round(args: list) -> Any:
    value, places = _num(args[0]), (args[1] if len(args) > 1 else 0)
    return None if value is None else round(value, places) if places else int(round(value))


SIMPLE: dict[str, Callable[[list], Any]] = {
    "$add": _arith(lambda *v: sum(v)),
    "$subtract": _arith(lambda a, b: a - b),
    "$multiply": _arith(lambda *v: math.prod(v)),
    "$divide": _arith(lambda a, b: a / b),
    "$mod": _arith(lambda a, b: a % b),
    "$abs": _arith(abs),
    "$ceil": _arith(math.ceil),
    "$floor": _arith(math.floor),
    "$sqrt": _arith(math.sqrt),
    "$pow": _arith(pow),
    "$round": _round,
    "$trunc": _arith(lambda a, *_: int(a)),
    "$eq": lambda a: _cmp(a[0], a[1]) == 0,
    "$ne": lambda a: _cmp(a[0], a[1]) != 0,
    "$gt": lambda a: _cmp(a[0], a[1]) > 0,
    "$gte": lambda a: _cmp(a[0], a[1]) >= 0,
    "$lt": lambda a: _cmp(a[0], a[1]) < 0,
    "$lte": lambda a: _cmp(a[0], a[1]) <= 0,
    "$cmp": lambda a: _cmp(a[0], a[1]),
    "$and": lambda a: all(_truthy(v) for v in a),
    "$or": lambda a: any(_truthy(v) for v in a),
    "$not": lambda a: not _truthy(a[0]),
    "$in": lambda a: any(_cmp(a[0], v) == 0 for v in a[1] or []),
    "$concat": lambda a: None if any(v is None or v is _MISSING for v in a) else "".join(a),
    "$toLower": lambda a: "" if a[0] in (None, _MISSING) else str(a[0]).lower(),
    "$toUpper": lambda a: "" if a[0] in (None, _MISSING) else str(a[0]).upper(),
    "$toString": lambda a: None if a[0] in (None, _MISSING) else str(a[0]),
    "$strLenCP": lambda a: len(a[0]),
    "$substrCP": lambda a: a[0][a[1] : a[1] + a[2]],
    "$size": lambda a: len(a[0]) if isinstance(a[0], list) else _raise("$size needs an array"),
    "$isArray": lambda a: isinstance(a[0], list),
    "$arrayElemAt": lambda a: (
        a[0][a[1]] if isinstance(a[0], list) and -len(a[0]) <= a[1] < len(a[0]) else None
    ),
    "$concatArrays": lambda a: None if any(v is None for v in a) else [x for v in a for x in v],
    "$ifNull": lambda a: next((v for v in a if v is not None and v is not _MISSING), None),
    "$year": lambda a: (d := _date(a[0])) and d.year,
    "$month": lambda a: (d := _date(a[0])) and d.month,
    "$dayOfMonth": lambda a: (d := _date(a[0])) and d.day,
    "$hour": lambda a: (d := _date(a[0])) and d.hour,
    "$sum": lambda a: sum(
        v
        for v in (a[0] if len(a) == 1 and isinstance(a[0], list) else a)
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    ),  # fmt: skip
    "$avg": lambda a: _mean(a[0] if len(a) == 1 and isinstance(a[0], list) else a),
    "$max": lambda a: max(
        (v for v in (a[0] if len(a) == 1 and isinstance(a[0], list) else a) if v is not None),
        key=_key,
        default=None,
    ),  # fmt: skip
    "$min": lambda a: min(
        (v for v in (a[0] if len(a) == 1 and isinstance(a[0], list) else a) if v is not None),
        key=_key,
        default=None,
    ),  # fmt: skip
}


def _raise(message: str) -> Any:
    raise QueryError(message)


def _mean(values: Iterable[Any]) -> float | None:
    nums = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return sum(nums) / len(nums) if nums else None


TRUNC = {"year": 0, "month": 1, "day": 2, "hour": 3, "minute": 4}


def _date_trunc(date: Any, unit: str) -> str | None:
    d = _date(date)
    if d is None:
        return None
    if unit not in TRUNC:
        raise NotRunnable(f"$dateTrunc unit {unit}")
    parts = [d.year, d.month, d.day, d.hour, d.minute][: TRUNC[unit] + 1]
    parts += [1, 1, 1, 0, 0][len(parts) :]
    return datetime(*parts, tzinfo=d.tzinfo).isoformat()  # type: ignore[misc]


def evaluate(e: Any, doc: Any, variables: dict[str, Any]) -> Any:
    if isinstance(e, str):
        if e.startswith("$$"):
            name, _, rest = e[2:].partition(".")
            if name in ("ROOT", "CURRENT"):
                base = variables.get("ROOT", doc)
            elif name in variables:
                base = variables[name]
            elif name == "REMOVE":
                return _MISSING
            else:
                raise NotRunnable(f"variable $${name}")
            value = get(base, rest) if rest else base
            return None if value is _MISSING else value
        if e.startswith("$"):
            value = get(doc, e[1:])
            return None if value is _MISSING else value
        return e
    if isinstance(e, list):
        return [evaluate(x, doc, variables) for x in e]
    if not isinstance(e, dict):
        return e
    if len(e) == 1 and next(iter(e)).startswith("$"):
        op, arg = next(iter(e.items()))
        return _operator(op, arg, doc, variables)
    return {k: evaluate(v, doc, variables) for k, v in e.items()}


def _operator(op: str, arg: Any, doc: Any, variables: dict[str, Any]) -> Any:
    ev = lambda x: evaluate(x, doc, variables)  # noqa: E731
    if op == "$literal":
        return arg
    if op == "$cond":
        if isinstance(arg, dict):
            arg = [arg["if"], arg["then"], arg["else"]]
        return ev(arg[1]) if _truthy(ev(arg[0])) else ev(arg[2])
    if op == "$switch":
        for branch in arg["branches"]:
            if _truthy(ev(branch["case"])):
                return ev(branch["then"])
        if "default" not in arg:
            raise QueryError("$switch found no branch and has no default")
        return ev(arg["default"])
    if op in ("$filter", "$map"):
        items = ev(arg["input"])
        if items is None:
            return None
        name = arg.get("as", "this")
        body = arg["cond"] if op == "$filter" else arg["in"]
        out = []
        for item in items:
            value = evaluate(body, doc, {**variables, name: item})
            if op == "$map":
                out.append(value)
            elif _truthy(value):
                out.append(item)
        return out
    if op == "$let":
        bound = {k: ev(v) for k, v in arg["vars"].items()}
        return evaluate(arg["in"], doc, {**variables, **bound})
    if op == "$dateTrunc":
        return _date_trunc(ev(arg["date"]), arg["unit"])
    if op == "$dateToString":
        d = _date(ev(arg["date"]))
        return (
            None if d is None else d.strftime(arg.get("format", "%Y-%m-%dT%H:%M:%S.%LZ").replace("%L", "000"))
        )
    if op == "$regexMatch":
        value = ev(arg["input"])
        return (
            isinstance(value, str)
            and re.search(arg["regex"], value, _flags(arg.get("options", ""))) is not None
        )
    if op in SIMPLE:
        values = ev(arg) if isinstance(arg, list) else [ev(arg)]
        return SIMPLE[op](values)
    raise NotRunnable(f"expression operator {op}")


# ---- accumulators ---------------------------------------------------------------------------------
def _accumulate(op: str, arg: Any, docs: list[Any]) -> Any:
    if op == "$count":
        return len(docs)
    values = [evaluate(arg, d, {}) for d in docs]
    if op == "$sum":
        return sum(v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    if op == "$avg":
        return _mean(values)
    if op in ("$min", "$max"):
        present = [v for v in values if v is not None]
        if not present:
            return None
        return (min if op == "$min" else max)(present, key=_key)
    if op == "$first":
        return values[0] if values else None
    if op == "$last":
        return values[-1] if values else None
    if op == "$push":
        return values
    if op == "$addToSet":
        out: list[Any] = []
        for v in values:
            if not any(_cmp(v, o) == 0 for o in out):
                out.append(v)
        return out
    raise NotRunnable(f"accumulator {op}")


# ---- stages ---------------------------------------------------------------------------------------
def _project(docs: list[dict], spec: dict) -> list[dict]:
    flags = [v for k, v in spec.items() if v in (0, 1, True, False) and k != "_id"]
    excluding = bool(flags) and not any(flags)
    out = []
    for doc in docs:
        if excluding:
            new = json.loads(json.dumps(doc))
            for k, v in spec.items():
                if v in (0, False):
                    _unset(new, k)
        else:
            new = {}
            if spec.get("_id", 1) not in (0, False) and "_id" in doc:
                new["_id"] = doc["_id"]
            for k, v in spec.items():
                if k == "_id" and v in (0, 1, True, False):
                    continue
                if v in (1, True):
                    value = get(doc, k)
                    if value is not _MISSING:
                        _set(new, k, value)
                elif v not in (0, False):
                    value = evaluate(v, doc, {})
                    if value is not _MISSING:
                        _set(new, k, value)
        out.append(new)
    return out


def _sort(docs: list[dict], spec: dict) -> list[dict]:
    for key, order in reversed(list(spec.items())):
        if not isinstance(order, int):
            raise NotRunnable("$meta sort")
        docs = sorted(docs, key=lambda d, k=key: _key(get(d, k)), reverse=order == -1)
    return docs


class Engine:
    """Runs query files against the mock collections of one workspace."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[tuple[str | None, str], list[dict]] = {}

    def collection(self, name: str, db: str | None) -> list[dict]:
        key = (db, name)
        if key not in self._cache:
            base = self.root / "mongo"
            files = [base / db / f"{name}.jsonl"] if db else sorted(base.glob(f"*/{name}.jsonl"))
            files = [f for f in files if f.is_file() and not f.is_symlink()]
            if len(files) != 1:
                raise QueryError(
                    f"no mock collection {name!r}" if not files else f"{name!r} is ambiguous, set db"
                )
            docs = []
            with files[0].open(encoding="utf-8") as f:
                for i, line in enumerate(f):
                    if i >= MAX_DOCUMENTS:
                        raise QueryError("the mock collection is too large")
                    if line.strip():
                        docs.append(json.loads(line))
            self._cache[key] = docs
        return [json.loads(json.dumps(d)) for d in self._cache[key]]

    def run(self, query: dict) -> list[dict]:
        db = query.get("db")
        docs = self.collection(query["collection"], db)
        if "find" in query:
            docs = [d for d in docs if matches(d, query["find"])]
            if "sort" in query:
                docs = _sort(docs, query["sort"])
            docs = docs[query.get("skip", 0) :]
            if "limit" in query and query["limit"]:
                docs = docs[: query["limit"]]
            if "projection" in query:
                docs = _project(docs, query["projection"])
            return docs
        return self.pipeline(docs, query["aggregate"], db)

    def pipeline(self, docs: list[dict], stages: list[dict], db: str | None) -> list[dict]:
        for stage in stages:
            ((name, arg),) = stage.items()
            docs = self.stage(name, arg, docs, db)
        return docs

    def stage(self, name: str, arg: Any, docs: list[dict], db: str | None) -> list[dict]:
        if name == "$match":
            return [d for d in docs if matches(d, arg)]
        if name == "$project":
            return _project(docs, arg)
        if name in ("$addFields", "$set"):
            for d in docs:
                for k, v in arg.items():
                    value = evaluate(v, d, {})
                    if value is _MISSING:
                        _unset(d, k)
                    else:
                        _set(d, k, value)
            return docs
        if name == "$unset":
            for d in docs:
                for k in [arg] if isinstance(arg, str) else arg:
                    _unset(d, k)
            return docs
        if name == "$sort":
            return _sort(docs, arg)
        if name == "$limit":
            return docs[:arg]
        if name == "$skip":
            return docs[arg:]
        if name == "$count":
            return [{arg: len(docs)}] if docs else []
        if name == "$group":
            groups: dict[str, tuple[Any, list[dict]]] = {}
            for d in docs:
                key = evaluate(arg["_id"], d, {})
                groups.setdefault(json.dumps(key, sort_keys=True), (key, []))[1].append(d)
            out = []
            for key, members in groups.values():
                row = {"_id": key}
                for field, acc in arg.items():
                    if field != "_id":
                        ((op, expr),) = acc.items()
                        row[field] = _accumulate(op, expr, members)
                out.append(row)
            return out
        if name == "$sortByCount":
            grouped = self.stage("$group", {"_id": arg, "count": {"$sum": 1}}, docs, db)
            return sorted(grouped, key=lambda d: -d["count"])
        if name == "$unwind":
            spec = {"path": arg} if isinstance(arg, str) else arg
            path, keep = spec["path"][1:], spec.get("preserveNullAndEmptyArrays", False)
            index = spec.get("includeArrayIndex")
            out = []
            for d in docs:
                value = get(d, path)
                if isinstance(value, list) and value:
                    for i, item in enumerate(value):
                        new = json.loads(json.dumps(d))
                        _set(new, path, item)
                        if index:
                            _set(new, index, i)
                        out.append(new)
                elif value is not _MISSING and value is not None and not isinstance(value, list):
                    out.append(d)
                elif keep:
                    out.append(d)
            return out
        if name == "$lookup":
            if "pipeline" in arg or "let" in arg:
                raise NotRunnable("$lookup with a pipeline")
            foreign = self.collection(arg["from"], db)
            for d in docs:
                local = get(d, arg["localField"])
                local = None if local is _MISSING else local
                target = {"$in": local} if isinstance(local, list) else local
                d[arg["as"]] = [f for f in foreign if _field_matches(get(f, arg["foreignField"]), target)]
            return docs
        if name in ("$replaceRoot", "$replaceWith"):
            expr = arg["newRoot"] if name == "$replaceRoot" else arg
            out = []
            for d in docs:
                new = evaluate(expr, d, {})
                if not isinstance(new, dict):
                    raise QueryError("the new root is not a document")
                out.append(new)
            return out
        if name == "$facet":
            return [{k: self.pipeline(json.loads(json.dumps(docs)), v, db) for k, v in arg.items()}]
        raise NotRunnable(f"stage {name}")


def run_query(workspace: Path, text: str) -> list[dict]:
    query = json.loads(text)
    try:
        return Engine(workspace).run(query)
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError, re.error) as e:
        raise QueryError(f"the query fails on the mock data ({type(e).__name__})") from None
