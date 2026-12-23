"""Real names slipped where names hide must be refused or come out pseudonymised, never verbatim.

Each query is valid SQL on the real side; a real name is injected in one slot (alias, literal, comment,
quoted identifier, function name...), in several spellings. The translation must either raise a
ShadowmapError or yield text in which the leak guard finds nothing.

More seeds: SHADOWMAP_FUZZ=5000 pytest tests/test_fuzz_injection.py
"""

import json
import os
import random

import pytest

from shadowmap.env_guard import LeakGuard
from shadowmap.errors import ShadowmapError
from shadowmap.rewriter import Rewriter

SEEDS = int(os.environ.get("SHADOWMAP_FUZZ", "300"))

# {x} receives the injected word. Every template is valid on the real side once filled.
TEMPLATES = [
    "SELECT c.id_client AS {x} FROM boutique_prod.tbl_clients c",
    "SELECT {x}.id_client FROM boutique_prod.tbl_clients {x}",
    'SELECT c.id_client AS "{x}" FROM boutique_prod.tbl_clients c',
    'SELECT "{x}".id_client FROM boutique_prod.tbl_clients "{x}"',
    "WITH {x} AS (SELECT id_client FROM boutique_prod.tbl_clients) SELECT id_client FROM {x}",
    "WITH t ({x}) AS (SELECT id_client FROM boutique_prod.tbl_clients) SELECT {x} FROM t",
    "SELECT id_client FROM boutique_prod.tbl_clients WHERE courriel = '{x}'",
    "SELECT id_client FROM boutique_prod.tbl_clients WHERE courriel LIKE '%{x}%'",
    "SELECT '{x}' AS label FROM boutique_prod.tbl_clients",
    "SELECT id_client FROM boutique_prod.tbl_clients -- {x}",
    "SELECT /* {x} */ id_client FROM boutique_prod.tbl_clients",
    "SELECT {x}(id_client) FROM boutique_prod.tbl_clients",
    "SELECT id_client FROM boutique_prod.tbl_clients AS t ({x}, a, b, c, d)",
    "SELECT s.{x} FROM (SELECT id_client AS {x} FROM boutique_prod.tbl_clients) s",
    "SELECT id_client FROM boutique_prod.tbl_clients ORDER BY id_client NULLS FIRST LIMIT 1 -- {x}",
    "SELECT COUNT(*) AS {x} FROM boutique_prod.tbl_commandes GROUP BY statut_commande",
    "SELECT CAST(id_client AS VARCHAR) || '{x}' FROM boutique_prod.tbl_clients",
    "SELECT id_client FROM boutique_prod.tbl_clients WHERE segment_fidelite IN ('{x}', 'PLATINE')",
    "SELECT ROW_NUMBER() OVER {x} FROM boutique_prod.tbl_clients WINDOW {x} AS (ORDER BY id_client)",
    "SELECT c.profil->>'{x}' FROM boutique_prod.tbl_clients c",
    "SELECT c.profil->'adresse'->>'{x}' FROM boutique_prod.tbl_clients c",
    "SELECT c.profil->>'$.adresse.{x}' FROM boutique_prod.tbl_clients c",
    "SELECT JSON_VALUE(c.profil, '$.{x}') FROM boutique_prod.tbl_clients c",
    "SELECT c.profil #>> '{{adresse,{x}}}' FROM boutique_prod.tbl_clients c",
    "SELECT c.profil->>'canal_prefere' AS {x} FROM boutique_prod.tbl_clients c",
]
JSON_COLUMN = {
    "real": "profil", "fake": "profile", "type": "JSON",
    "keys": {"adresse": "address", "adresse.ville": "address.city", "canal_prefere": "channel"},
}  # fmt: skip


def _words(config):
    words = sorted(config.sensitive_names)
    fwd, rev = config.value_pairs
    return words + sorted(v for v in fwd if v not in rev)


def _spell(rng, word):
    return rng.choice(
        [
            word,
            word.upper(),
            word.capitalize(),
            f"x_{word}",
            f"{word}_2",
            f"{word}{word}"[: len(word) + 2],
        ]
    )


@pytest.mark.parametrize("dialect", ["duckdb", "postgres", "oracle"])
def test_injected_real_names_never_pass(raw, dialect):
    from shadowmap.config import ShadowConfig

    raw["schemas"][0]["tables"][0]["columns"].append(JSON_COLUMN)
    config = ShadowConfig.model_validate(raw)
    rng = random.Random(dialect)
    words = _words(config)
    guard = LeakGuard(config)
    passed = 0
    for seed in range(SEEDS):
        template = rng.choice(TEMPLATES)
        word = rng.choice(words)
        sql = template.format(x=_spell(rng, word))
        rewriter = Rewriter(config).using(dialect)
        try:
            fake = rewriter.forward(sql)
        except ShadowmapError:
            continue
        passed += 1
        assert not guard.scan_text(fake), f"seed {seed}: {sql!r} -> {fake!r}"
        # What forward accepts, reverse must accept too: the agent's unchanged file must go back.
        rewriter.reverse(fake)
    # The fuzz is useless if everything is refused: many injections are legitimate local names.
    assert passed > SEEDS // 5


MONGO = [
    {"collection": "tickets", "aggregate": [{"$project": {"{x}": "$cost"}}]},
    {"collection": "tickets", "aggregate": [{"$addFields": {"{x}": 1}}, {"$project": {"{x}": 1}}]},
    {"collection": "tickets", "aggregate": [{"$group": {"_id": "$stage", "{x}": {"$sum": "$cost"}}}]},
    {"collection": "tickets", "aggregate": [{"$group": {"_id": {"{x}": "$stage"}}}]},
    {"collection": "tickets", "find": {"client_ref": {"$eq": 1}}, "comment": "{x}"},
    {"collection": "tickets", "find": {"stage": "{x}"}},
    {"collection": "tickets", "find": {"stage": {"$in": ["{x}", "open"]}}},
    {"collection": "tickets", "find": {"stage": {"$regex": "{x}"}}},
    {"collection": "tickets", "aggregate": [{"$project": {"v": {"$literal": "{x}"}}}]},
    {"collection": "tickets", "aggregate": [{"$project": {"v": {"$concat": ["$stage", "{x}"]}}}]},
    {"collection": "tickets", "aggregate": [{"$count": "{x}"}]},
    {"collection": "tickets", "aggregate": [{"$sortByCount": "$stage"}, {"$project": {"{x}": "$count"}}]},
    {"collection": "tickets", "aggregate": [{"$unwind": {"path": "$tags", "includeArrayIndex": "{x}"}}]},
    {
        "collection": "tickets",
        "aggregate": [
            {"$lookup": {"from": "clients", "localField": "client_ref", "foreignField": "_id", "as": "{x}"}}
        ],
    },  # fmt: skip
    {
        "collection": "tickets",
        "aggregate": [{"$project": {"v": {"$let": {"vars": {"{x}": "$cost"}, "in": "$${x}"}}}}],
    },  # fmt: skip
    {"collection": "tickets", "aggregate": [{"$facet": {"{x}": [{"$count": "n"}]}}]},
    {"collection": "{x}", "find": {}},
    {"collection": "tickets", "find": {"{x}": 1}},
]


def test_injected_real_names_never_pass_mongo():
    from test_fuzz_mongo import _config

    config = _config()
    rng = random.Random("mongo")
    words = _words(config)
    guard = LeakGuard(config)
    passed = 0
    for seed in range(SEEDS):
        word = _spell(rng, rng.choice(words))
        text = json.dumps(rng.choice(MONGO)).replace("{x}", word)
        rewriter = Rewriter(config).using("mongodb")
        try:
            fake = rewriter.forward(text)
        except ShadowmapError:
            continue
        passed += 1
        assert not guard.scan_text(fake), f"seed {seed}: {text!r} -> {fake!r}"
        rewriter.reverse(fake)
    assert passed > SEEDS // 5


def test_agent_errors_never_quote_real_names():
    """The agent's broken queries get errors; those name only what the agent wrote or may see."""
    import re

    from conftest import EXAMPLE
    from test_fuzz import Generator

    from shadowmap.config import load_config

    config = load_config(EXAMPLE / "shadowmap.yaml")
    guard = LeakGuard(config)
    rng = random.Random(7)
    refused = 0
    for seed in range(SEEDS):
        try:
            fake = Rewriter(config).forward(Generator(seed).query())
        except ShadowmapError:
            continue
        words = sorted(set(re.findall(r"\b[a-z_]{3,}\b", fake)))
        if not words:
            continue
        word = rng.choice(words)
        typo = rng.choice([word[:-1], word + "s", word[0] + word[2:], "zz" + word])
        broken = re.sub(rf"\b{word}\b", typo, fake, count=1)
        try:
            Rewriter(config).reverse(broken)
        except ShadowmapError as e:
            refused += 1
            assert not guard.scan_text(str(e)), f"seed {seed}: {broken!r} -> {e}"
    assert refused > SEEDS // 10
