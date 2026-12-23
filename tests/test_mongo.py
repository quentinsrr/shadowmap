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


def test_engine_runs_find_and_aggregate(tmp_path):
    from shadowmap.mongo_eval import NotRunnable, QueryError, run_query

    coll = tmp_path / "mongo" / "db" / "orders.jsonl"
    coll.parent.mkdir(parents=True)
    docs = [
        {
            "_id": 1,
            "state": "a",
            "total": 10,
            "at": "2025-01-05T10:00:00",
            "tags": ["x", "y"],
            "ship": {"town": "p"},
        },
        {"_id": 2, "state": "b", "total": 30, "at": "2025-02-01T00:00:00", "tags": ["y"]},
        {"_id": 3, "state": "a", "total": 5.5, "at": "2025-02-09T00:00:00", "tags": []},
    ]
    coll.write_text("\n".join(json.dumps(d) for d in docs))
    (tmp_path / "mongo" / "db" / "people.jsonl").write_text('{"_id": 9, "order": 1, "name": "n"}\n')

    def run(q):
        return run_query(tmp_path, json.dumps(q))

    assert [
        d["_id"] for d in run({"collection": "orders", "find": {"tags": "y"}, "sort": {"total": -1}})
    ] == [2, 1]
    assert run({"collection": "orders", "find": {"total": {"$gt": 6}, "ship.town": {"$exists": False}}}) == [
        docs[1]
    ]
    assert run(
        {"collection": "orders", "find": {"state": {"$in": ["b"]}}, "projection": {"total": 1, "_id": 0}}
    ) == [{"total": 30}]
    grouped = run({"collection": "orders", "aggregate": [
        {"$group": {"_id": {"$dateTrunc": {"date": "$at", "unit": "month"}}, "sum": {"$sum": "$total"},
                    "n": {"$sum": 1}, "states": {"$addToSet": "$state"}}},
        {"$sort": {"_id": 1}},
    ]})  # fmt: skip
    assert [(g["sum"], g["n"]) for g in grouped] == [(10, 1), (35.5, 2)]
    unwound = run({"collection": "orders", "aggregate": [{"$unwind": "$tags"}, {"$sortByCount": "$tags"}]})
    assert unwound[0] == {"_id": "y", "count": 2}
    joined = run({"collection": "orders", "aggregate": [
        {"$match": {"_id": 1}},
        {"$lookup": {"from": "people", "localField": "_id", "foreignField": "order", "as": "who"}},
        {"$project": {"n": {"$size": "$who"}, "big": {"$cond": [{"$gte": ["$total", 10]}, "yes", "no"]}}},
    ]})  # fmt: skip
    assert joined == [{"_id": 1, "n": 1, "big": "yes"}]
    assert run({"collection": "orders", "aggregate": [{"$count": "k"}]}) == [{"k": 3}]
    with pytest.raises(NotRunnable):
        run({"collection": "orders", "aggregate": [{"$bucketAuto": {"groupBy": "$total", "buckets": 2}}]})
    with pytest.raises(QueryError):
        run({"collection": "missing", "find": {}})
    with pytest.raises(QueryError):
        run({"collection": "orders", "aggregate": [{"$project": {"x": {"$add": ["$state", 1]}}}]})


def test_review_runs_mongo_queries_and_mongo_run(project, tmp_path):  # noqa: F811
    private = project / "private"
    cfg = private / "shadowmap.yaml"
    cfg.write_text(cfg.read_text().replace("schemas:\n", "schemas:" + CRM + "\n", 1))
    ws = project / "ws"
    run("generate", "-o", ws)
    good = ws / "sql" / "by_phase.json"
    good.write_text(json.dumps({"collection": "requests", "aggregate": [{"$sortByCount": "$phase"}]}))
    report = run("validate", "-w", ws, good)
    assert "PASS  execution" in report
    bad = ws / "sql" / "bad.json"
    bad.write_text(
        json.dumps({"collection": "requests", "aggregate": [{"$project": {"x": {"$add": ["$phase", 1]}}}]})
    )
    assert "FAIL  execution" in run("validate", "-w", ws, bad, code=1)
    out = run("mongo-run", good, "-w", ws)
    assert '"count"' in out and "document(s)" in out


def test_mcp_run_mongo(project):  # noqa: F811
    from shadowmap.cli import Context
    from shadowmap.mcp_server import McpServer

    private = project / "private"
    cfg = private / "shadowmap.yaml"
    cfg.write_text(cfg.read_text().replace("schemas:\n", "schemas:" + CRM + "\n", 1))
    ws = project / "ws"
    run("generate", "-o", ws)
    ctx = Context.load(cfg)
    server = McpServer(ctx.config, ws / "shadow.duckdb", ctx.rewriter, ctx.lineage(), ctx.guard())

    def call(query):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "run_mongo", "arguments": {"query": json.dumps(query)}}}  # fmt: skip
        return server.handle(message)["result"]

    ok = call({"collection": "requests", "aggregate": [{"$count": "n"}]})
    assert not ok["isError"] and '"n": 40' in ok["content"][0]["text"]
    assert call({"collection": "requests", "aggregate": [{"$out": "copy"}]})["isError"]
    refused = call({"collection": "tickets", "find": {}})
    assert refused["isError"] and "tickets" not in refused["content"][0]["text"]


def test_engine_runs_buckets_graphs_windows_and_lookup_pipelines(tmp_path):
    from shadowmap.mongo_eval import QueryError, run_query

    base = tmp_path / "mongo" / "db"
    base.mkdir(parents=True)
    staff = [{"_id": 1, "boss": None, "pay": 10, "team": "a"}, {"_id": 2, "boss": 1, "pay": 30, "team": "a"},
             {"_id": 3, "boss": 2, "pay": 20, "team": "b"}, {"_id": 4, "boss": 2, "pay": 20, "team": "a"}]  # fmt: skip
    (base / "staff.jsonl").write_text("\n".join(json.dumps(d) for d in staff))

    def run(*stages):
        return run_query(tmp_path, json.dumps({"collection": "staff", "aggregate": list(stages)}))

    buckets = run({"$bucket": {"groupBy": "$pay", "boundaries": [0, 15, 25], "default": "high"}})
    assert buckets == [{"_id": 0, "count": 1}, {"_id": 15, "count": 2}, {"_id": "high", "count": 1}]
    with pytest.raises(QueryError):
        run({"$bucket": {"groupBy": "$pay", "boundaries": [0, 15]}})
    chain = run({"$match": {"_id": 3}}, {"$graphLookup": {"from": "staff", "startWith": "$boss",
                 "connectFromField": "boss", "connectToField": "_id", "as": "up", "depthField": "d"}})  # fmt: skip
    assert [(u["_id"], u["d"]) for u in chain[0]["up"]] == [(2, 0), (1, 1)]
    windows = run({"$setWindowFields": {"partitionBy": "$team", "sortBy": {"pay": 1}, "output": {
        "running": {"$sum": "$pay", "window": {"documents": ["unbounded", "current"]}},
        "rank": {"$rank": {}}, "prev": {"$shift": {"output": "$pay", "by": -1, "default": 0}}}}})  # fmt: skip
    team_a = [(d["_id"], d["running"], d["rank"], d["prev"]) for d in windows if d["team"] == "a"]
    assert team_a == [(1, 10, 1, 0), (4, 30, 2, 10), (2, 60, 3, 20)]
    joined = run({"$match": {"_id": 2}}, {"$lookup": {"from": "staff", "let": {"me": "$_id"}, "as": "reports",
                 "pipeline": [{"$match": {"$expr": {"$eq": ["$boss", "$$me"]}}}, {"$count": "n"}]}})  # fmt: skip
    assert joined[0]["reports"] == [{"n": 2}]


def test_renaming_a_parent_field_renames_its_siblings(tmp_path):
    from shadowmap.mapping_file import MappingFile, name_warnings

    path = tmp_path / "shadowmap.yaml"
    path.write_text("seed: 3\nschemas:" + CRM)
    mapping = MappingFile(path)
    rows = mapping.rows()["rows"]
    city = next(r for r in rows if r["real"] == "site.city")
    mapping.rename([{"path": city["path"], "fake": "place.town"}], mapping.read()[1])
    columns = yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"]
    assert {c["real"]: c["fake"] for c in columns}["site.region"] == "place.area"
    assert name_warnings("_id", "_id") == [] and name_warnings("cost", "cost")


@pytest.mark.parametrize("parent_first", [True, False])
def test_sibling_changes_saved_together_keep_the_new_parent(tmp_path, parent_first):
    """The page sends every edited row; a sibling still showing the old parent must not undo its rename."""
    from shadowmap.mapping_file import MappingFile

    path = tmp_path / "shadowmap.yaml"
    path.write_text("seed: 3\nschemas:" + CRM)
    mapping = MappingFile(path)
    rows = {r["real"]: r for r in mapping.rows()["rows"]}
    changes = [
        {"path": rows["site.city"]["path"], "fake": "place.town"},
        {"path": rows["site.region"]["path"], "fake": "location.zone"},
    ]
    mapping.rename(changes if parent_first else changes[::-1], mapping.read()[1])
    columns = yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"]
    fakes = {c["real"]: c["fake"] for c in columns}
    assert fakes["site.city"] == "place.town" and fakes["site.region"] == "place.zone"


def test_engine_matches_mongodb_on_projection_and_missing_fields(tmp_path):
    """Checked against MongoDB 7: parents stay even empty, absent fields leave their key out."""
    from shadowmap.mongo_eval import Engine

    path = tmp_path / "mongo" / "db" / "c.jsonl"
    path.parent.mkdir(parents=True)
    docs = [{"_id": 1, "a": 2, "site": {"floor": 1}, "items": [{"x": 1, "y": 2}, 3]}, {"_id": 2, "a": 5}]
    path.write_text("\n".join(json.dumps(d) for d in docs))
    engine = Engine(tmp_path)
    got = engine.run({"collection": "c", "aggregate": [
        {"$project": {"up": {"$add": ["$a", 1]}, "site.region": 1, "items.x": 1, "gone": "$nothing"}}]})  # fmt: skip
    assert got == [{"_id": 1, "site": {}, "items": [{"x": 1}], "up": 3}, {"_id": 2, "up": 6}]
    assert list(got[0]) == ["_id", "site", "items", "up"]  # included fields first, in document order
    groups = engine.run(
        {"collection": "c", "aggregate": [{"$group": {"_id": {"f": "$site.floor", "a": "$a"}}}]}
    )
    assert {json.dumps(g["_id"], sort_keys=True) for g in groups} == {'{"a": 2, "f": 1}', '{"a": 5}'}


def test_engine_strings_like_mongodb():
    """Checked against MongoDB 7: $toString(42.0) is "42", $toString(true) is "true"."""
    from shadowmap.mongo_eval import evaluate

    cases = [{"$toString": 42.0}, {"$toString": True}, {"$toUpper": 1.5}, {"$toString": False}]
    assert [evaluate(e, {}, {}) for e in cases] == ["42", "true", "1.5", "false"]


def test_an_unknown_field_suggests_a_close_fake_name_to_the_agent():
    from test_fuzz_mongo import _config

    from shadowmap.errors import UnknownIdentifierError
    from shadowmap.rewriter import Rewriter

    config = _config()
    table = config.schemas[0].tables[0]
    field = table.columns[1]
    query = json.dumps({"collection": table.fake, "find": {field.fake + "x": 1}})
    with pytest.raises(UnknownIdentifierError, match=f"did you mean '{field.fake}'") as err:
        Rewriter(config).using("mongodb").reverse(query)
    assert field.real not in str(err.value)
    with pytest.raises(UnknownIdentifierError, match=f"did you mean '{table.fake}'") as err:
        Rewriter(config).using("mongodb").reverse(json.dumps({"collection": table.fake + "x", "find": {}}))
    assert table.real not in str(err.value)
