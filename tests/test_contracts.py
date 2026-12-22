import dataclasses

import duckdb
import pytest

from shadowmap.contracts import check_query, check_tables
from shadowmap.errors import ReplayError
from shadowmap.replay import DryRunReplayExecutor, prepare
from shadowmap.synth_db import lock_down, populate


@pytest.fixture
def con(config):
    with duckdb.connect() as con:
        populate(con, config)
        lock_down(con, config)
        yield con


def failed(report):
    return [c.name for c in report.checks if c.status == "fail"]


def test_example_query_passes(con, config, rewriter, queries):
    sql = rewriter.forward(queries["monthly_revenue"])
    report = check_query(con, config, sql, config.contract("monthly_revenue"), rewriter)
    assert report.ok, report.to_text()


def test_broken_projection(con, config, rewriter):
    report = check_query(
        con, config, "SELECT id FROM shop.orders", config.contract("monthly_revenue"), rewriter
    )
    assert failed(report) == ["projection"]


def test_result_rules(con, config, rewriter):
    sql = (
        "SELECT CAST(o.ordered_at AS VARCHAR) AS period, o.state AS tier, 0 AS order_count, "
        "CAST(-1 AS DECIMAL(38,2)) AS revenue FROM shop.orders AS o"
    )
    report = check_query(con, config, sql, config.contract("monthly_revenue"), rewriter)
    assert failed(report) == [
        "result.period type",
        "result.tier regex",
        "result.order_count >= 1",
        "result.revenue >= 0",
    ]


def test_table_corruption_is_detected(con, config):
    con.execute(
        "UPDATE shop.order_items SET quantity = 99 WHERE order_id = (SELECT min(order_id) FROM shop.order_items)"
    )
    con.execute("UPDATE shop.customers SET referrer_id = 12345 WHERE id = 1")
    assert failed(check_tables(con, config)) == [
        "shop.customers.referrer_id foreign key",
        "shop.order_items.quantity <= 8",
    ]


def test_writes_are_checked_then_rolled_back(con, config, rewriter):
    before = con.execute("SELECT sum(quantity) FROM shop.order_items").fetchone()
    assert check_query(con, config, "UPDATE shop.order_items SET quantity = 2", None, rewriter).ok
    bad = check_query(con, config, "UPDATE shop.order_items SET quantity = 50", None, rewriter)
    assert failed(bad) == ["shop.order_items.quantity <= 8"]
    assert con.execute("SELECT sum(quantity) FROM shop.order_items").fetchone() == before


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_text('/etc/passwd')",
        "COPY shop.orders TO '/tmp/shadowmap_escape.csv'",
        "SELECT 1; SELECT 2",
        "SELECT nope FROM shop.orders",
        "ATTACH 'other.db'",
    ],
)
def test_unsafe_or_invalid_statements_fail(con, config, rewriter, sql):
    assert not check_query(con, config, sql, None, rewriter).ok


def test_dry_run_replay(con, config, rewriter):
    request = prepare(con, config, rewriter, "SELECT email FROM shop.customers")
    result = DryRunReplayExecutor(rewriter).replay(request)
    assert (result.status, result.rows) == ("dry-run", None)
    assert "boutique_prod.tbl_clients" in request.real_sql


def test_replay_gates(con, config, rewriter):
    executor = DryRunReplayExecutor(rewriter)
    failed_check = prepare(con, config, rewriter, "SELECT nope FROM shop.customers")
    assert failed_check.real_sql == ""
    with pytest.raises(ReplayError, match="failed"):
        executor.replay(failed_check)
    good = prepare(con, config, rewriter, "SELECT email FROM shop.customers")
    with pytest.raises(ReplayError, match="modified"):
        executor.replay(dataclasses.replace(good, real_sql="DROP TABLE x"))
    write = prepare(con, config, rewriter, "DELETE FROM shop.order_items WHERE quantity = 8")
    with pytest.raises(ReplayError, match="writes"):
        executor.replay(write)
    assert DryRunReplayExecutor(rewriter, allow_writes=True).replay(write).status == "dry-run"
