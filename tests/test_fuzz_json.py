"""Random JSON path queries must return the same rows on a real twin and on its translation.

The twin holds documents with real keys; the mock holds the same documents with the fake keys.
More seeds: SHADOWMAP_FUZZ=5000 pytest tests/test_fuzz_json.py
"""

import json
import os
import random

import duckdb
import pytest

from shadowmap.config import ShadowConfig
from shadowmap.errors import ShadowmapError
from shadowmap.rewriter import Rewriter

SEEDS = int(os.environ.get("SHADOWMAP_FUZZ", "200"))
KEYS = {
    "adresse": "address",
    "adresse.ville": "address.city",
    "adresse.cp": "address.zip",
    "canal": "channel",
}
LEAVES = ["adresse.ville", "adresse.cp", "canal"]


def _document(rng):
    doc = {"adresse": {"ville": rng.choice(["Tours", "Blois", "Paris"]), "cp": str(rng.randint(1, 4))}}
    if rng.random() < 0.8:
        doc["canal"] = rng.choice(["mail", "sms"])
    return doc


def _rename(doc, prefix=""):
    out = {}
    for key, value in doc.items():
        path = f"{prefix}{key}"
        fake = KEYS[path].split(".")[-1]
        out[fake] = _rename(value, path + ".") if isinstance(value, dict) else value
    return out


@pytest.fixture
def twin(raw):
    raw["real_dialect"] = "duckdb"
    raw["mask_numbers"] = False
    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": KEYS}
    )
    config = ShadowConfig.model_validate(raw)
    rng = random.Random(3)
    docs = [_document(rng) for _ in range(40)]
    real, fake = duckdb.connect(), duckdb.connect()
    real.execute(
        "CREATE SCHEMA boutique_prod; CREATE TABLE boutique_prod.tbl_clients (id_client INT, profil JSON)"
    )
    fake.execute("CREATE SCHEMA shop; CREATE TABLE shop.customers (id INT, profile JSON)")
    for i, doc in enumerate(docs):
        real.execute("INSERT INTO boutique_prod.tbl_clients VALUES (?, ?)", [i, json.dumps(doc)])
        fake.execute("INSERT INTO shop.customers VALUES (?, ?)", [i, json.dumps(_rename(doc))])
    return config, real, fake


def _path(rng, leaf):
    parts = leaf.split(".")
    style = rng.randrange(3)
    if style == 0:
        return "c.profil->>'$." + leaf + "'"
    if style == 1 and len(parts) == 2:
        return f"c.profil->'{parts[0]}'->>'{parts[1]}'"
    return f"json_extract_string(c.profil, '$.{leaf}')"


def _query(rng):
    leaf = rng.choice(LEAVES)
    select = _path(rng, rng.choice(LEAVES))
    where = f"{_path(rng, leaf)} IS NOT NULL" if rng.random() < 0.5 else f"length({_path(rng, leaf)}) > 4"
    return f"SELECT c.id_client, {select} AS v FROM boutique_prod.tbl_clients c WHERE {where} ORDER BY 1"


def test_json_queries_return_the_same_rows(twin):
    config, real, fake = twin
    rng = random.Random(9)
    compared = 0
    for seed in range(SEEDS):
        sql = _query(rng)
        try:
            translated = Rewriter(config).forward(sql)
        except ShadowmapError:
            continue
        compared += 1
        assert fake.execute(translated).fetchall() == real.execute(sql).fetchall(), f"seed {seed}: {sql}"
    assert compared > SEEDS * 0.9
