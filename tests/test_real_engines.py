"""Round trips checked on real engines, in throwaway Docker containers.

Skipped by default. Run with Docker available:
    SHADOWMAP_REAL=1 pytest tests/test_real_engines.py
Each test starts its own container and removes it; nothing else on the machine is touched.
"""

import datetime
import json
import os
import random
import shutil
import subprocess
import time
import uuid

import duckdb
import pytest
import sqlglot
import yaml
from conftest import EXAMPLE
from test_fuzz import Generator
from test_fuzz_mongo import Generator as MongoGenerator
from test_fuzz_mongo import _config, _rename, _twin, _values

from shadowmap.config import ShadowConfig, load_config
from shadowmap.errors import ShadowmapError
from shadowmap.mongo_eval import Engine, NotRunnable, QueryError
from shadowmap.rewriter import Rewriter
from shadowmap.synth_db import populate

QUERIES = int(os.environ.get("SHADOWMAP_FUZZ", "300"))
pytestmark = pytest.mark.skipif(
    os.environ.get("SHADOWMAP_REAL") != "1" or not shutil.which("docker"),
    reason="needs SHADOWMAP_REAL=1 and Docker",
)


def _container(image: str, ready: list[str], *env: str, wait: int = 120):
    name = f"shadowmap-test-{uuid.uuid4().hex[:8]}"
    args = [a for e in env for a in ("-e", e)]
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, *args, image], check=True, capture_output=True
    )
    for _ in range(wait):
        if subprocess.run(["docker", "exec", name, *ready], capture_output=True).returncode == 0:
            return name
        time.sleep(1)
    subprocess.run(["docker", "stop", name], capture_output=True)
    pytest.fail(f"{image} did not start")


def _exec(name: str, command: list[str], text: str) -> tuple[int, str]:
    result = subprocess.run(
        ["docker", "exec", "-i", name, *command], input=text, capture_output=True, text=True
    )
    return result.returncode, result.stdout + result.stderr


@pytest.fixture
def postgres():
    name = _container(
        "postgres:17-alpine", ["pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-q"], "POSTGRES_PASSWORD=x"
    )
    yield lambda sql: _exec(
        name, ["psql", "-h", "127.0.0.1", "-U", "postgres", "-qAt", "-v", "ON_ERROR_STOP=1"], sql
    )
    subprocess.run(["docker", "stop", name], capture_output=True)


@pytest.fixture
def mongo():
    name = _container("mongo:7", ["mongosh", "--quiet", "--eval", "db.runCommand({ping:1}).ok"])
    yield lambda script: _exec(name, ["mongosh", "--quiet", "--file", "/dev/stdin"], script)
    subprocess.run(["docker", "stop", name], capture_output=True)


@pytest.fixture
def oracle():
    name = _container(
        "gvenzl/oracle-free:23.26.3-slim-faststart", ["healthcheck.sh"], "ORACLE_PASSWORD=x", wait=600
    )
    header = (
        "set heading off feedback off pagesize 0 linesize 4000 numwidth 30\n"
        "alter session set nls_date_format='YYYY-MM-DD';\nwhenever sqlerror exit 1\n"
    )
    yield lambda sql: _exec(name, ["sqlplus", "-s", "system/x@FREEPDB1"], header + sql + "\nexit\n")
    subprocess.run(["docker", "stop", name], capture_output=True)


def _real_tables(config):
    """The mock data under real names: (schema, table, columns, rows)."""
    con = duckdb.connect()
    populate(con, config)
    for s in config.schemas:
        for t in s.tables:
            cols = []
            for c in t.columns:
                whens = " ".join(f"WHEN '{f}' THEN '{r}'" for r, f in c.values.items())
                cols.append((f"CASE {c.fake} {whens} END" if whens else c.fake) + f" AS {c.real}")
            rel = con.sql(f"SELECT {', '.join(cols)} FROM {s.fake}.{t.fake}")
            yield s.real, t.real, list(zip(rel.columns, map(str, rel.types), strict=True)), rel.fetchall()


def _literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, datetime.datetime):
        return f"TIMESTAMP '{value:%Y-%m-%d %H:%M:%S}'"
    if isinstance(value, datetime.date):
        return f"DATE '{value:%Y-%m-%d}'"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


@pytest.mark.parametrize("masked", [False, True], ids=["plain", "masked-numbers"])
def test_postgres_round_trip_keeps_rows(postgres, masked):
    config = load_config(EXAMPLE / "shadowmap.yaml").model_copy(update={"mask_numbers": masked})
    setup = []
    for schema, table, columns, rows in _real_tables(config):
        setup.append(f"CREATE SCHEMA IF NOT EXISTS {schema};")
        setup.append(f"CREATE TABLE {schema}.{table} ({', '.join(f'{n} {t}' for n, t in columns)});")
        setup += [f"INSERT INTO {schema}.{table} VALUES ({', '.join(map(_literal, r))});" for r in rows]
    code, out = postgres("\n".join(setup))
    assert code == 0, out[-500:]
    checked = 0
    for seed in range(QUERIES):
        sql = Generator(seed).query()
        rewriter = Rewriter(config)
        try:
            back = rewriter.reverse(rewriter.forward(sql))
        except ShadowmapError:
            continue
        before, after = postgres(sql + ";"), postgres(back.rstrip().rstrip(";") + ";")
        assert before[0] == after[0] == 0, (sql, back, after[1][-300:])
        assert sorted(before[1].splitlines()) == sorted(after[1].splitlines()), (sql, back)
        checked += 1
    assert checked > QUERIES * 0.95


ORACLE_TYPES = {"INTEGER": "NUMBER", "BIGINT": "NUMBER", "VARCHAR": "VARCHAR2(4000)", "DATE": "DATE"}


def test_oracle_round_trip_keeps_rows(oracle):
    base = load_config(EXAMPLE / "shadowmap.yaml").model_copy(update={"mask_numbers": False})
    config = base.model_copy(update={"real_dialect": "oracle"})
    setup, users = [], set()
    for schema, table, columns, rows in _real_tables(base):
        if schema not in users:
            users.add(schema)
            setup.append(f"CREATE USER {schema} IDENTIFIED BY x QUOTA UNLIMITED ON users;")
        types = ", ".join(
            f"{n} {ORACLE_TYPES.get(t, t if t == 'TIMESTAMP' else 'NUMBER')}" for n, t in columns
        )
        setup.append(f"CREATE TABLE {schema}.{table} ({types});")
        setup += [f"INSERT INTO {schema}.{table} VALUES ({', '.join(map(_literal, r))});" for r in rows]
    code, out = oracle("\n".join(setup) + "\nCOMMIT;")
    assert code == 0, out[-500:]
    checked = invalid = 0
    for seed in range(QUERIES):
        sql = sqlglot.transpile(Generator(seed).query(), read="postgres", write="oracle")[0]
        rewriter = Rewriter(config)
        try:
            back = rewriter.reverse(rewriter.forward(sql))
        except ShadowmapError:
            continue
        before = oracle(sql + ";")
        if before[0]:  # sqlglot wrote something Oracle rejects: not shadowmap's doing
            invalid += 1
            continue
        after = oracle(back.rstrip().rstrip(";") + ";")
        assert after[0] == 0, (sql, back, after[1][-300:])
        assert sorted(before[1].splitlines()) == sorted(after[1].splitlines()), (sql, back)
        checked += 1
    assert checked > QUERIES * 0.9, (checked, invalid)


def _mongo_js(db: str, query: dict) -> str:
    coll = f"db.getSiblingDB({json.dumps(db)}).getCollection({json.dumps(query['collection'])})"
    if "aggregate" in query:
        return f"{coll}.aggregate({json.dumps(query['aggregate'])}).toArray()"
    out = f"{coll}.find({json.dumps(query.get('find', {}))}, {json.dumps(query.get('projection', {}))})"
    for key in ("sort", "skip", "limit"):
        if key in query:
            out += f".{key}({json.dumps(query[key])})"
    return out + ".toArray()"


def _unordered(query: dict) -> bool:
    """Stages whose output order MongoDB leaves undefined, or that pick among ties."""
    stages = query.get("aggregate", [])
    return any(
        k in st for st in stages for k in ("$group", "$setWindowFields", "$sortByCount", "$limit", "$facet")
    )


def _norm(value):
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, float):
        return int(value) if value.is_integer() else round(value, 6)
    return value


def test_mongodb_translation_keeps_documents(mongo, tmp_path):
    config = _config()
    twin = _twin(random.Random(0))
    mock = {"requests": [_rename(d, config, "tickets") for d in twin["tickets"]],
            "accounts": [_rename(d, config, "clients") for d in twin["clients"]]}  # fmt: skip
    pairs = []
    for seed in range(QUERIES):
        query = MongoGenerator(seed).query()
        try:
            pairs.append((query, json.loads(Rewriter(config).using("mongodb").forward(json.dumps(query)))))
        except ShadowmapError:
            continue
    load = ";".join(
        f"db.getSiblingDB('{db}').getCollection('{c}').insertMany({json.dumps(docs)})"
        for db, data in (("real", twin), ("mock", mock))
        for c, docs in data.items()
    )
    calls = ",".join(f"[{_mongo_js('real', q)},{_mongo_js('mock', f)}]" for q, f in pairs)
    code, out = mongo(f"{load};print(EJSON.stringify([{calls}], {{relaxed: true}}))")
    assert code == 0, out[-500:]
    renamed = {}
    for table in config.schemas[0].tables:
        for column in table.columns:
            renamed.update(column.values)

    def mapped(v):
        if isinstance(v, list):
            return [mapped(x) for x in v]
        if isinstance(v, str):
            return renamed.get(v, renamed.get(v.lower(), v).upper() if v.isupper() else v)
        return v

    for coll, docs in twin.items():
        path = tmp_path / "mongo" / "db" / f"{coll}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(d) for d in docs))
    engine = Engine(tmp_path)

    differ = engine_differ = ran = 0
    for (query, _), (real, fake) in zip(pairs, json.loads(out.strip().splitlines()[-1]), strict=True):
        want, got = _norm(mapped(_values(real))), _norm(_values(fake))
        if want != got and not (_unordered(query) and sorted(map(repr, want)) == sorted(map(repr, got))):
            differ += 1
        # The mock engine the agent uses must agree with MongoDB itself.
        try:
            mine = _norm(_values(json.loads(json.dumps(engine.run(query), default=str))))
        except (NotRunnable, QueryError):
            continue
        ran += 1
        theirs = _norm(_values(real))
        if mine != theirs and not (
            _unordered(query) and sorted(map(repr, mine)) == sorted(map(repr, theirs))
        ):
            engine_differ += 1
    # A $limit after ties may keep different documents on each side: MongoDB does not fix which.
    assert differ <= len(pairs) // 100, differ
    assert ran > len(pairs) * 0.9 and engine_differ <= len(pairs) // 100, (ran, engine_differ)


def _jsonb_path(rng, leaf: str) -> str:
    """One PostgreSQL spelling of a JSON path, chosen at random."""
    parts = leaf.split(".")
    quoted = ", ".join(f"'{p}'" for p in parts)
    return rng.choice(
        [
            f"c.profil->>'{parts[0]}'" if len(parts) == 1 else f"c.profil->'{parts[0]}'->>'{parts[1]}'",
            "c.profil #>> '{" + ",".join(parts) + "}'",
            f"jsonb_extract_path_text(c.profil, {quoted})",
            "(c.profil #> '{" + ",".join(parts) + "}')::text",
            f"jsonb_extract_path(c.profil, {quoted})::text",
        ]
    )


def _json_setup(dialect: str):
    """The example with a JSON column on its first table, and 30 documents to put in it."""
    raw = yaml.safe_load((EXAMPLE / "shadowmap.yaml").read_text())
    raw.update(mask_numbers=False, real_dialect=dialect)
    keys = {
        "adresse": "address",
        "adresse.ville": "address.city",
        "adresse.cp": "address.zip",
        "canal": "channel",
    }
    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": keys}
    )
    rng = random.Random(1)
    docs = []
    for _ in range(30):
        doc = {"adresse": {"ville": rng.choice(["Tours", "Blois"]), "cp": str(rng.randint(1, 4))}}
        if rng.random() < 0.7:
            doc["canal"] = rng.choice(["mail", "sms"])
        docs.append(json.dumps(doc))
    target = f"{raw['schemas'][0]['real']}.{raw['schemas'][0]['tables'][0]['real']}"
    return ShadowConfig.model_validate(raw), target, docs, rng


def test_postgres_json_paths_keep_rows(postgres):
    config, target, docs, rng = _json_setup("postgres")
    values = ", ".join(f"({i}, '{d}'::jsonb)" for i, d in enumerate(docs))
    code, out = postgres(
        f"CREATE SCHEMA {target.split('.')[0]}; CREATE TABLE {target} (id_client int, profil jsonb);"
        f"INSERT INTO {target} VALUES {values};"
    )
    assert code == 0, out[-500:]
    for _ in range(QUERIES):
        shown = _jsonb_path(rng, rng.choice(["adresse.ville", "adresse.cp", "canal"]))
        kept = _jsonb_path(rng, rng.choice(["canal", "adresse.cp"]))
        sql = f"SELECT c.id_client, {shown} AS v FROM {target} c WHERE {kept} IS NOT NULL ORDER BY 1, 2"
        rewriter = Rewriter(config).using("postgres")
        back = rewriter.reverse(rewriter.forward(sql))
        assert postgres(sql) == postgres(back), (sql, back)


def test_oracle_json_value_keeps_rows(oracle):
    config, target, docs, rng = _json_setup("oracle")
    setup = [
        f"CREATE USER {target.split('.')[0]} IDENTIFIED BY x QUOTA UNLIMITED ON users;",
        f"CREATE TABLE {target} (id_client NUMBER, profil JSON);",
        *(f"INSERT INTO {target} VALUES ({i}, '{d}');" for i, d in enumerate(docs)),
        "COMMIT;",
    ]
    code, out = oracle("\n".join(setup))
    assert code == 0, out[-500:]
    for _ in range(QUERIES):
        shown, kept = (
            rng.choice(["adresse.ville", "adresse.cp", "canal"]),
            rng.choice(["canal", "adresse.cp"]),
        )
        sql = (
            f"SELECT c.id_client, JSON_VALUE(c.profil, '$.{shown}') AS v FROM {target} c"
            f" WHERE JSON_VALUE(c.profil, '$.{kept}') IS NOT NULL ORDER BY 1, 2"
        )
        back = Rewriter(config).reverse(Rewriter(config).forward(sql))
        before, after = oracle(sql + ";"), oracle(back.rstrip().rstrip(";") + ";")
        assert before[0] == 0 and before == after, (sql, back, after[1][-300:])
