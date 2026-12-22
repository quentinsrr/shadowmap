import json

import pytest
import yaml
from test_cli import project, run  # noqa: F401 - fixture

from shadowmap.config import ShadowConfig
from shadowmap.errors import ConfigError, UnknownIdentifierError, UnsupportedSQLError
from shadowmap.mongo_import import draft_collections
from shadowmap.rewriter import Rewriter

CRM = """
  - real: crm
    fake: field_ops
    dialect: mongodb
    tables:
      - real: tickets
        fake: requests
        rows: 40
        columns:
          - {real: _id, fake: _id, type: VARCHAR, primary_key: true}
          - {real: stage, fake: phase, type: VARCHAR, values: {escalated: raised, closed: done}}
          - {real: cost, fake: effort, type: DOUBLE}
          - {real: client_ref, fake: account_ref, type: INT}
          - {real: site.city, fake: location.town, type: VARCHAR}
          - {real: site.region, fake: location.area, type: VARCHAR}
          - {real: opened_at, fake: logged_at, type: TIMESTAMP}
      - real: agents
        fake: staff
        rows: 10
        columns:
          - {real: _id, fake: _id, type: VARCHAR, primary_key: true}
          - {real: squad, fake: team, type: VARCHAR}
"""


def config(**extra) -> ShadowConfig:
    data = yaml.safe_load("seed: 3\nschemas:" + CRM)
    data.update(extra)
    return ShadowConfig.model_validate(data)


def mongo(cfg=None):
    return Rewriter(cfg or config()).using("mongodb")


PIPELINE = {
    "collection": "tickets",
    "aggregate": [
        {
            "$match": {
                "stage": "escalated",
                "cost": {"$gte": 250.5},
                "site.city": {"$in": ["Nantes", "Brest"]},
            }
        },
        {"$lookup": {"from": "agents", "localField": "client_ref", "foreignField": "_id", "as": "owner"}},
        {"$unwind": {"path": "$owner", "preserveNullAndEmptyArrays": True}},
        {
            "$group": {
                "_id": {
                    "squad": "$owner.squad",
                    "week": {"$dateTrunc": {"date": "$opened_at", "unit": "week"}},
                },
                "spent": {"$sum": "$cost"},
                "n": {"$sum": 1},
            }
        },
        {"$match": {"$expr": {"$gt": ["$spent", 1000]}}},
        {"$project": {"_id": 0, "squad": "$_id.squad", "spent": {"$round": ["$spent", 2]}}},
        {"$sort": {"spent": -1}},
        {"$limit": 20},
    ],
}


def test_aggregate_round_trip_masks_names_and_values():
    r = mongo()
    fake = r.forward(json.dumps(PIPELINE))
    for real in (
        "tickets",
        "stage",
        "escalated",
        "cost",
        "250.5",
        "Nantes",
        "site",
        "city",
        "squad",
        "spent",
    ):
        assert real not in fake
    doc = json.loads(fake)
    match = doc["aggregate"][0]["$match"]
    assert doc["collection"] == "requests" and match["phase"] == "raised"
    assert "location.town" in match and isinstance(match["effort"]["$gte"], float)
    assert doc["aggregate"][1]["$lookup"]["from"] == "staff"
    assert json.loads(r.reverse(fake)) == PIPELINE
    assert r.analyze(json.dumps(PIPELINE), "real")[0].reads == {("crm", "tickets"), ("crm", "agents")}


def test_find_with_projection_sort_and_operators():
    query = {
        "collection": "tickets",
        "find": {
            "$or": [{"stage": {"$ne": "closed"}}, {"site.region": {"$regex": "^Bre", "$options": "i"}}],
            "opened_at": {"$exists": True},
            "cost": {"$not": {"$lt": 10}},
        },
        "projection": {"stage": 1, "site.city": 1, "_id": 0},
        "sort": {"opened_at": -1},
        "limit": 5,
    }
    r = mongo()
    fake = json.loads(r.forward(json.dumps(query)))
    assert fake["projection"] == {"phase": 1, "location.town": 1, "_id": 0}
    assert fake["find"]["$or"][0] == {"phase": {"$ne": "done"}}
    assert fake["sort"] == {"logged_at": -1} and fake["limit"] == 5
    assert json.loads(r.reverse(json.dumps(fake))) == query


@pytest.mark.parametrize(
    "query, error",
    [
        ({"collection": "tickets", "find": {"secret_field": 1}}, UnknownIdentifierError),
        ({"collection": "nowhere", "find": {}}, UnknownIdentifierError),
        ({"collection": "tickets", "find": {"$where": "this.cost > 1"}}, UnsupportedSQLError),
        ({"collection": "tickets", "aggregate": [{"$densify": {}}]}, UnsupportedSQLError),
        (
            {"collection": "tickets", "aggregate": [{"$project": {"x": {"$function": {}}}}]},
            UnsupportedSQLError,
        ),
        ({"collection": "tickets", "find": {}, "aggregate": []}, UnsupportedSQLError),
        ({"collection": "tickets", "find": {"site.city.zip": "1"}}, UnknownIdentifierError),
    ],
)
def test_refuses_what_it_cannot_translate(query, error):
    with pytest.raises(error):
        mongo().forward(json.dumps(query))


def test_errors_never_quote_real_names():
    with pytest.raises(UnknownIdentifierError) as e:
        mongo().forward(json.dumps({"collection": "tickets", "find": {"secret_field": 1}}))
    assert "secret_field" not in str(e.value)


def test_agent_names_and_outputs():
    fake = {
        "collection": "requests",
        "aggregate": [
            {"$addFields": {"bucket": {"$cond": [{"$gt": ["$effort", 5]}, "big", "small"]}}},
            {"$group": {"_id": "$bucket", "total": {"$sum": "$effort"}}},
            {"$out": "requests_by_bucket"},
        ],
    }
    r = mongo()
    real = json.loads(r.reverse(json.dumps(fake)))
    assert (
        real["collection"] == "tickets" and real["aggregate"][0]["$addFields"]["bucket"]["$cond"][1] == "big"
    )
    assert real["aggregate"][1]["$group"]["total"] == {"$sum": "$cost"}
    statement = r.analyze(json.dumps(fake), "fake")[0]
    assert statement.reads == {("crm", "tickets")}


def test_nested_names_are_checked():
    data = yaml.safe_load("seed: 3\nschemas:" + CRM)
    columns = data["schemas"][0]["tables"][0]["columns"]
    columns.append({"real": "site.zip", "fake": "place.zip", "type": "VARCHAR"})
    with pytest.raises(ValueError, match="two fake names"):
        ShadowConfig.model_validate(data)
    data["schemas"][0]["dialect"] = None
    columns.pop()
    with pytest.raises(ValueError, match="dialect: mongodb"):
        ShadowConfig.model_validate(data)
    with pytest.raises(ValueError, match="SQL dialect"):
        config(real_dialect="mongodb")


def test_draft_from_documents_and_validator():
    sample = {
        "invoices": [
            {"_id": {"$oid": "65f0"}, "total": 12.5, "paid": True, "customer": {"name": "x", "zip": "37000"}},
            {"_id": {"$oid": "65f1"}, "total": 3, "issued": "2025-01-02T10:00:00Z", "customer": {"name": "y"}},
        ],
        "events": {"$jsonSchema": {"required": ["kind"], "properties": {"kind": {"bsonType": "string"},
                                                                        "at": {"bsonType": "date"}}}},
    }  # fmt: skip
    draft = draft_collections(json.dumps(sample), "billing")
    schema = draft.data["schemas"][0]
    assert schema["dialect"] == "mongodb"
    columns = {c["real"]: c for c in schema["tables"][0]["columns"]}
    assert columns["total"]["type"] == "DOUBLE" and columns["total"]["nullable"] is False
    assert columns["issued"]["type"] == "TIMESTAMP" and "nullable" not in columns["issued"]
    assert columns["customer.zip"]["fake"].split(".")[0] == columns["customer.name"]["fake"].split(".")[0]
    events = {c["real"]: c for c in schema["tables"][1]["columns"]}
    assert events["kind"]["nullable"] is False and events["at"]["type"] == "TIMESTAMP"
    ShadowConfig.model_validate(yaml.safe_load(draft.to_yaml()))
    with pytest.raises(ConfigError):
        draft_collections("[1, 2]", "billing")


def test_workspace_review_and_apply(project, tmp_path):  # noqa: F811
    private = project / "private"
    cfg = private / "shadowmap.yaml"
    text = cfg.read_text().replace("schemas:\n", "schemas:" + CRM + "\n", 1)
    text = text.replace('queries: ["sql/*.sql"]', 'queries: ["sql/*.sql", "mongo/*.json"]')
    cfg.write_text(text)
    (private / "mongo").mkdir()
    (private / "mongo" / "escalations.json").write_text(json.dumps(PIPELINE))
    ws = project / "ws"
    run("generate", "-o", ws)
    assert "field_ops" not in (ws / "schema.sql").read_text()
    lines = (ws / "mongo" / "field_ops" / "requests.jsonl").read_text().splitlines()
    assert len(lines) == 40 and "town" in json.loads(lines[0]).get("location", {"town": 0})
    manifest = json.loads((ws / "manifest.json").read_text())
    assert any(t.get("store") == "mongodb" for t in manifest["tables"])
    fake = next((ws / "sql").glob("*.json"))
    run("validate", "-w", ws, fake)
    fake.write_text(fake.read_text().replace('"$limit": 20', '"$limit": 30'))
    (ws / "sql" / "open_requests.json").write_text(
        json.dumps({"collection": "requests", "find": {"phase": "raised"}, "projection": {"effort": 1}})
    )
    out = run("review", "-w", ws)
    assert '"$limit": 30' in out and '"stage": "escalated"' in out
    run("review", "-w", ws, "--apply", "--yes")
    assert '"$limit": 30' in (private / "mongo" / "escalations.json").read_text()


def test_buckets_graph_and_windows_round_trip():
    query = {
        "collection": "tickets",
        "aggregate": [
            {"$graphLookup": {"from": "tickets", "startWith": "$client_ref", "connectFromField": "client_ref",
                              "connectToField": "client_ref", "as": "chain", "maxDepth": 2, "depthField": "hops",
                              "restrictSearchWithMatch": {"stage": "closed"}}},
            {"$setWindowFields": {"partitionBy": "$site.region", "sortBy": {"opened_at": 1},
                                  "output": {"running": {"$sum": "$cost", "window": {"documents": ["unbounded", "current"]}},
                                             "position": {"$rank": {}},
                                             "previous": {"$shift": {"output": "$cost", "by": -1, "default": 0}}}}},
            {"$bucket": {"groupBy": "$cost", "boundaries": [0, 100, 1000], "default": "other",
                         "output": {"total": {"$sum": "$cost"}}}},
        ],
    }  # fmt: skip
    r = mongo()
    fake = r.forward(json.dumps(query))
    for real in ("chain", "hops", "running", "region", '"other"', "1000"):
        assert real not in fake
    assert json.loads(r.reverse(fake)) == query
    auto = {
        "collection": "tickets",
        "aggregate": [{"$bucketAuto": {"groupBy": "$cost", "buckets": 4, "granularity": "R5"}}],
    }
    assert json.loads(r.reverse(r.forward(json.dumps(auto)))) == auto


def test_arrays_in_drafts_and_mock_collections(tmp_path):
    from shadowmap.synth_db import build_database

    sample = {
        "orders": [
            {
                "_id": 1,
                "tags": ["a", "b"],
                "lines": [{"sku": "x", "qty": 2}, {"sku": "y", "qty": 1}],
                "note": "n",
            },
            {"_id": 2, "tags": [], "lines": [{"sku": "z", "qty": 5}]},
        ]
    }
    draft = draft_collections(json.dumps(sample), "sales")
    table = draft.data["schemas"][0]["tables"][0]
    assert table["arrays"] == ["lines", "tags"]
    cfg = ShadowConfig.model_validate(yaml.safe_load(draft.to_yaml()))
    counts = build_database(cfg, tmp_path / "db.duckdb", tmp_path / "mongo")
    fake = cfg.schemas[0].tables[0]
    paths = fake.array_paths()
    docs = [json.loads(line) for line in next((tmp_path / "mongo").rglob("*.jsonl")).read_text().splitlines()]
    assert len(docs) == counts[f"{cfg.schemas[0].fake}.{fake.fake}"] == 100
    lines, tags = paths["lines"], paths["tags"]
    assert all(isinstance(d[lines], list) and 1 <= len(d[lines]) <= 3 for d in docs)
    assert all(isinstance(d.get(tags, []), list) for d in docs)
    assert any(isinstance(e, dict) and e for d in docs for e in d[lines])
    data = yaml.safe_load(draft.to_yaml())
    data["schemas"][0]["tables"][0]["arrays"] = ["unknown"]
    with pytest.raises(ValueError, match="not a field"):
        ShadowConfig.model_validate(data)
