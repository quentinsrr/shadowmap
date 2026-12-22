import duckdb
import pytest

from shadowmap.config import ShadowConfig
from shadowmap.contracts import check_tables
from shadowmap.errors import SynthesisError
from shadowmap.synth_db import populate


def dump(config):
    with duckdb.connect() as con:
        counts = populate(con, config)
        return {t: con.execute(f"SELECT * FROM {t}").fetchall() for t in counts}


def test_same_seed_same_data(config, raw):
    assert dump(config) == dump(config)
    raw["seed"] += 1
    assert dump(ShadowConfig.model_validate(raw)) != dump(config)


def test_generated_data_honours_every_contract(config):
    with duckdb.connect() as con:
        counts = populate(con, config)
        assert counts["shop.order_items"] == 1500
        report = check_tables(con, config)
        assert report.ok, report.to_text()
        nulls, total = con.execute(
            "SELECT count(*) - count(referrer_id), count(*) FROM shop.customers"
        ).fetchone()
        assert 0 < nulls < total


def test_impossible_constraints(raw):
    raw["schemas"][0]["tables"][3]["rows"] = 600 * 40 + 1  # more rows than (order, product) pairs
    raw["schemas"][0]["tables"][2]["rows"] = 2
    raw["schemas"][0]["tables"][3]["rows"] = 2 * 40 + 1
    with pytest.raises(SynthesisError, match="primary keys"):
        dump(ShadowConfig.model_validate(raw))


def test_unique_foreign_key_needs_enough_parents(raw):
    orders = raw["schemas"][0]["tables"][2]
    orders["columns"][1]["unique"] = True
    with pytest.raises(SynthesisError, match="parent rows"):
        dump(ShadowConfig.model_validate(raw))
