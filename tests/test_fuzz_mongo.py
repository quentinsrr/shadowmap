"""Random MongoDB queries must give the same documents on a real twin and on its mock translation.

The real twin holds documents with real names and values; the mock holds the same documents renamed
through the mapping. Each random query runs on the twin, its translation on the mock, and the results
are compared value by value (names differ by design). More seeds: SHADOWMAP_FUZZ=5000.
"""

import json
import os
import random

import pytest
import yaml

from shadowmap.config import ShadowConfig
from shadowmap.errors import ShadowmapError
from shadowmap.mongo_eval import Engine, NotRunnable, QueryError
from shadowmap.rewriter import Rewriter

SEEDS = int(os.environ.get("SHADOWMAP_FUZZ", "150"))
MAPPING = """
seed: 11
mask_numbers: false
schemas:
  - real: crm
    fake: field_ops
    dialect: mongodb
    tables:
      - real: tickets
        fake: requests
        arrays: [tags]
        columns:
          - {real: _id, fake: _id, type: INT, primary_key: true}
          - {real: stage, fake: phase, type: VARCHAR, values: {escalated: raised, closed: done, open: fresh}}
          - {real: cost, fake: effort, type: DOUBLE}
          - {real: client_ref, fake: account_ref, type: INT}
          - {real: site.region, fake: location.area, type: VARCHAR, values: {north: up, south: down}}
          - {real: site.floor, fake: location.level, type: INT}
          - {real: tags, fake: labels, type: VARCHAR, values: {urgent: hot, vip: gold}}
      - real: clients
        fake: accounts
        columns:
          - {real: _id, fake: _id, type: INT, primary_key: true}
          - {real: tier, fake: rank, type: VARCHAR, values: {gold: premium, basic: plain}}
"""
ENUMS = {
    "stage": ["escalated", "closed", "open"],
    "site.region": ["north", "south"],
    "tags": ["urgent", "vip"],
    "tier": ["gold", "basic"],
}
NUMBERS = ["cost", "client_ref", "site.floor"]


def _config() -> ShadowConfig:
    return ShadowConfig.model_validate(yaml.safe_load(MAPPING))


def _twin(rng: random.Random) -> dict[str, list[dict]]:
    tickets = []
    for i in range(30):
        doc: dict = {"_id": i}
        if rng.random() < 0.9:
            doc["stage"] = rng.choice(ENUMS["stage"])
        doc["cost"] = rng.choice([1.5, 2.0, 10.25, 40.0, 99.5])
        doc["client_ref"] = rng.randint(0, 6)
        site = {}
        if rng.random() < 0.8:
            site["region"] = rng.choice(ENUMS["site.region"])
        site["floor"] = rng.randint(0, 3)
        doc["site"] = site
        doc["tags"] = rng.sample(ENUMS["tags"], rng.randint(0, 2))
        tickets.append(doc)
    clients = [{"_id": i, "tier": rng.choice(ENUMS["tier"])} for i in range(6)]
    return {"tickets": tickets, "clients": clients}


def _rename(value, config: ShadowConfig, table: str):
    """Real twin document -> mock document, through the mapping."""
    t = next(t for s in config.schemas for t in s.tables if t.real == table)
    columns = {c.real: c for c in t.columns}

    def walk(v, prefix):
        if isinstance(v, dict):
            out = {}
            for k, x in v.items():
                path = prefix + k
                col = columns.get(path)
                fake = col.fake.split(".")[-1] if col else next(
                    c.fake.split(".")[path.count(".")] for c in t.columns if c.real.startswith(path + ".")
                )  # fmt: skip
                out[fake] = walk(x, path + ".")
            return out
        if isinstance(v, list):
            return [walk(x, prefix) for x in v]
        col = columns.get(prefix.rstrip("."))
        return col.values.get(v, v) if col is not None and isinstance(v, str) else v

    return walk(value, "")


class Generator:
    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)
        self.n = 0

    def name(self) -> str:
        self.n += 1
        return self.rng.choice(["stage", "cost", "total", f"out_{self.n}", "tier"])

    def condition(self) -> dict:
        r = self.rng.random()
        if r < 0.3:
            field = self.rng.choice(list(ENUMS)[:3])
            return {field: self.rng.choice(ENUMS[field])}
        if r < 0.5:
            field = self.rng.choice(list(ENUMS)[:3])
            return {field: {"$in": self.rng.sample(ENUMS[field], 2)}}
        if r < 0.7:
            return {self.rng.choice(NUMBERS): {self.rng.choice(["$gt", "$lte"]): self.rng.choice([2, 10, 3])}}
        if r < 0.8:
            return {"site.region": {"$exists": self.rng.random() < 0.5}}
        if r < 0.9:
            return {"$or": [self.condition(), self.condition()]}
        return {"$expr": {"$gt": ["$cost", {"$multiply": ["$client_ref", 5]}]}}

    def stages(self) -> list[dict]:
        out: list[dict] = []
        grouped = False
        for _ in range(self.rng.randint(1, 4)):
            r = self.rng.random()
            if grouped:
                out.append({"$limit": self.rng.randint(1, 5)})
                continue
            if r < 0.3:
                out.append({"$match": self.condition()})
            elif r < 0.4:
                out.append({"$unwind": "$tags"})
            elif r < 0.5:
                out.append({"$addFields": {self.name(): {"$add": ["$cost", "$site.floor"]}}})
            elif r < 0.6:
                out.append({"$sort": {self.rng.choice(NUMBERS): self.rng.choice([1, -1]), "_id": 1}})
            elif r < 0.64:
                out.append({"$setWindowFields": {"partitionBy": "$stage", "sortBy": {"cost": 1},
                                                 "output": {f"w_{self.n}": {"$sum": "$cost", "window": {
                                                     "documents": [self.rng.choice(["unbounded", -1]), "current"]}},
                                                            f"r_{self.n}": {"$rank": {}}}}})  # fmt: skip
                self.n += 1
            elif r < 0.67:
                out.append({"$bucket": {"groupBy": "$cost", "boundaries": [0, 5, 50], "default": 1000}})
                grouped = True
            elif r < 0.7 and self.rng.random() < 0.5:
                out.append({"$lookup": {"from": "clients", "let": {"ref": "$client_ref"}, "as": f"joined_{self.n}",
                            "pipeline": [{"$match": {"$expr": {"$eq": ["$_id", "$$ref"]}}}, {"$project": {"tier": 1}}]}})  # fmt: skip
            elif r < 0.7:
                out.append({"$lookup": {"from": "clients", "localField": "client_ref", "foreignField": "_id",
                                        "as": f"joined_{self.n}"}})  # fmt: skip
            elif r < 0.85:
                key = self.rng.choice(["$stage", "$site.region", {"s": "$stage", "f": "$site.floor"}])
                total = self.name() + "_sum"
                out.append(
                    {"$group": {"_id": key, total: {"$sum": "$cost"}, self.name() + "_n": {"$sum": 1}}}
                )
                # Mapped values sort differently: only order on numbers.
                out.append({"$sort": {total: -1}})
                grouped = True
            elif r < 0.93:
                out.append({"$project": {"cost": 1, "site.region": 1, self.name(): {"$toUpper": "$stage"}}})
                break
            else:
                out.append({"$count": self.name()})
                break
        return out

    def query(self) -> dict:
        if self.rng.random() < 0.3:
            q: dict = {"collection": "tickets", "find": self.condition()}
            if self.rng.random() < 0.5:
                q["sort"] = {self.rng.choice(NUMBERS): -1, "_id": 1}
            if self.rng.random() < 0.5:
                q["projection"] = {"stage": 1, "cost": 1}
            return q
        return {"collection": "tickets", "aggregate": self.stages()}


def _values(v):
    """Structure and values without names; strings are compared through the value mapping."""
    if isinstance(v, dict):
        return [_values(x) for x in v.values()]
    if isinstance(v, list):
        return [_values(x) for x in v]
    return v


def _engine(tmp_path, name, docs):
    root = tmp_path / name
    for coll, items in docs.items():
        path = root / "mongo" / "db" / f"{coll}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(d) for d in items))
    return Engine(root)


@pytest.mark.parametrize("seed", range(SEEDS))
def test_random_queries_keep_their_results(seed, tmp_path):
    config = _config()
    gen = Generator(seed)
    twin = _twin(random.Random(seed))
    mock = {"requests": [_rename(d, config, "tickets") for d in twin["tickets"]],
            "accounts": [_rename(d, config, "clients") for d in twin["clients"]]}  # fmt: skip
    real_engine, mock_engine = _engine(tmp_path, "real", twin), _engine(tmp_path, "mock", mock)
    rewriter = Rewriter(config).using("mongodb")
    query = gen.query()
    try:
        fake = rewriter.forward(json.dumps(query))
    except ShadowmapError:
        return  # refusing is allowed; changing the meaning is not
    assert json.loads(rewriter.reverse(fake)) == query
    for real_name in ("tickets", "clients", "escalated", "north", "urgent", '"stage"', '"site.'):
        assert real_name not in fake
    try:
        expected = real_engine.run(query)
    except NotRunnable:
        return
    except QueryError:
        with pytest.raises(QueryError):
            mock_engine.run(json.loads(fake))
        return
    got = mock_engine.run(json.loads(fake))
    renamed = {}
    for c in config.schemas[0].tables[0].columns + config.schemas[0].tables[1].columns:
        renamed.update(c.values)
    want = json.loads(json.dumps(_values(expected)), object_hook=None)

    def mapped(v):
        if isinstance(v, list):
            return [mapped(x) for x in v]
        if isinstance(v, str):
            return renamed.get(v, renamed.get(v.lower(), v).upper() if v.isupper() else v)
        return v

    assert _values(got) == mapped(want), (query, fake)
