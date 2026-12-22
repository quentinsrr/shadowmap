"""Random queries must return the same rows on the real twin and on the mock database.

More seeds: SHADOWMAP_FUZZ=5000 pytest tests/test_fuzz.py
"""

import os
import random

import pytest

from shadowmap.errors import CollisionError
from shadowmap.rewriter import Rewriter

SEEDS = int(os.environ.get("SHADOWMAP_FUZZ", "150"))
P = "boutique_prod"
TABLES = {
    "tbl_clients": ["id_client", "courriel", "segment_fidelite", "id_parrain"],
    "tbl_commandes": ["id_commande", "id_client", "statut_commande", "passee_le"],
    "tbl_articles": ["id_article", "reference_interne", "prix_achat_ht"],
}
KEYS = {"tbl_clients": "id_client", "tbl_commandes": "id_commande", "tbl_articles": "id_article"}
VALUES = {"segment_fidelite": ["PLATINE", "CUIVRE"], "statut_commande": ["ANNULEE", "EXPEDIEE"]}
NUMERIC = {"id_client", "id_parrain", "id_commande", "id_article", "prix_achat_ht"}


class Generator:
    def __init__(self, seed):
        self.rng = random.Random(seed)
        self.n = 0

    def name(self):
        """Local names reuse real vocabulary on purpose, to provoke captures."""
        self.n += 1
        pool = ["montant_ttc", "id_client", "courriel", "mois", "tbl_clients", "resultat", "a"]
        return f"{self.rng.choice(pool)}" if self.rng.random() < 0.4 else f"local_{self.n}"

    def source(self, depth):
        """SQL of a FROM item without alias, and its columns."""
        if depth and self.rng.random() < 0.4:
            sql, cols = self.select(depth - 1)
            return f"({sql})", cols
        table = self.rng.choice(list(TABLES))
        return f"{P}.{table}", TABLES[table]

    def predicate(self, label, cols):
        col = self.rng.choice(cols)
        ref = f"{label}.{col}" if self.rng.random() < 0.7 else col
        if col in VALUES:
            return f"{ref} IN ('{self.rng.choice(VALUES[col])}', 'autre')"
        if col in NUMERIC:
            return f"{ref} > {self.rng.randint(0, 60)}"
        return f"{ref} IS NOT NULL"

    def select(self, depth):
        rng = self.rng
        left, lcols = self.source(depth)
        la = self.name()
        sql_from, pool, where = f"{left} AS {la}", [(la, c) for c in lcols], [self.predicate(la, lcols)]
        numeric = [c for c in lcols if c in NUMERIC]
        if numeric and rng.random() < 0.5:
            right = rng.choice(list(TABLES))
            ra = f"j{self.n}"
            sql_from += f" {rng.choice(['JOIN', 'LEFT JOIN'])} {P}.{right} AS {ra}"
            sql_from += f" ON {ra}.{KEYS[right]} = {la}.{rng.choice(numeric)}"
            pool += [(ra, c) for c in TABLES[right]]
            where = [self.predicate(la, [c]) for c in lcols if c not in TABLES[right]][:1] or ["TRUE"]
        elif numeric and rng.random() < 0.4:
            # An inner table named like the outer alias would hide it (invalid in PostgreSQL).
            other = rng.choice([t for t in TABLES if t != la])
            where.append(
                f"EXISTS (SELECT 1 FROM {P}.{other} WHERE {KEYS[other]} = {la}.{rng.choice(numeric)})"
            )
        items, out = [], []
        for label, col in rng.sample(pool, rng.randint(1, min(4, len(pool)))):
            alias = self.name() if rng.random() < 0.4 else None
            shown = alias or col
            if shown in out:
                continue
            # A local alias hiding a typed column would make VALUES/NUMERIC lie about its content.
            if alias in NUMERIC | {"tbl_clients"} and col not in NUMERIC:
                continue
            items.append(f"{label}.{col}" + (f" AS {alias}" if alias else ""))
            out.append(shown)
        if not items:
            items, out = [f"{la}.{lcols[0]}"], [lcols[0]]
        return f"SELECT {', '.join(items)} FROM {sql_from} WHERE {' AND '.join(where)}", out

    def query(self):
        sql, cols = self.select(2)
        if self.rng.random() < 0.5:
            name = self.name()
            key = self.rng.choice(cols)
            return (
                f"WITH {name} AS ({sql}) SELECT {key}, COUNT(*) AS nb FROM {name} "
                f"GROUP BY {key} ORDER BY nb DESC, {key}"
            )
        return sql


def test_random_queries_are_equivalent(twin):
    config, con = twin
    mapped = {f: r for s in config.schemas for t in s.tables for c in t.columns for r, f in c.values.items()}
    refused = filled = 0
    for seed in range(SEEDS):
        sql = Generator(seed).query()
        expected = con.execute(sql).fetchall()
        rewriter = Rewriter(config)
        try:
            fake = rewriter.forward(sql)
        except CollisionError:
            refused += 1
            continue
        mock = [tuple(mapped.get(v, v) for v in row) for row in con.execute(fake).fetchall()]
        back = con.execute(rewriter.reverse(fake)).fetchall()
        assert sorted(mock, key=repr) == sorted(expected, key=repr), f"seed {seed}\n{sql}\n{fake}"
        assert sorted(back, key=repr) == sorted(expected, key=repr), f"seed {seed}\n{sql}\n{fake}"
        filled += bool(expected)
    assert refused < SEEDS * 0.05
    assert filled > SEEDS * 0.5


def test_masked_numbers_come_back(twin):
    """With masking on, the mock query differs but the real one returns the same rows."""
    config, con = twin
    config = config.model_copy(update={"mask_numbers": True})
    masked = 0
    for seed in range(80):
        sql = Generator(seed).query()
        rewriter = Rewriter(config)
        try:
            fake = rewriter.forward(sql)
        except CollisionError:
            continue
        masked += bool(rewriter.store.literals)
        back = con.execute(rewriter.reverse(fake)).fetchall()
        assert sorted(back, key=repr) == sorted(con.execute(sql).fetchall(), key=repr), f"seed {seed}"
    assert masked > 40


@pytest.mark.parametrize("word", ["tbl_", "client", "commande", "PLATINE", "local_"])
def test_random_queries_do_not_leak(config, word):
    for seed in range(60):
        try:
            assert word not in Rewriter(config).forward(Generator(seed).query())
        except CollisionError:
            continue
