import pytest

from shadowmap.errors import UnknownIdentifierError
from shadowmap.lineage import Lineage


def names(graph, part):
    return {t["table"] for t in graph.to_dict(part)["tables"]}


def test_foreign_key_slice_by_depth(config):
    graph = Lineage.build(config)
    assert names(graph, graph.slice("orders", 0)) == {"shop.orders"}
    assert names(graph, graph.slice("orders", 1)) == {"shop.orders", "shop.customers", "shop.order_items"}
    assert "shop.products" in names(graph, graph.slice("orders", 2))
    assert names(graph, graph.slice("orders", 5, "upstream")) == {"shop.orders", "shop.customers"}


def test_sql_flow(config, queries):
    graph = Lineage.build(config, queries.items())
    up = names(graph, graph.slice("monthly_sales", 1, "upstream"))
    assert up == {"reporting.monthly_sales", "shop.orders", "shop.customers", "shop.order_items"}


def test_column_lineage_goes_through_ctes(config, queries):
    graph = Lineage.build(config, queries.items())
    data = graph.to_dict(graph.slice("shop.order_items.amount", 1, "downstream"))
    assert {e["target"] for e in data["edges"]} == {
        "reporting.monthly_sales.revenue",
        "query:monthly_revenue.revenue",
        "query:top_customers.total",
        "query:top_customers." + graph.rewriter.file_name("rang"),
    }
    assert [c["name"] for t in data["tables"] if t["table"] == "shop.order_items" for c in t["columns"]] == [
        "order_id",
        "product_id",
        "amount",
    ]


def test_rendering_is_fake_by_default(config, queries):
    graph = Lineage.build(config, queries.items())
    part = graph.slice("orders", 3)
    for text in (graph.to_mermaid(part), str(graph.to_dict(part))):
        assert "tbl_" not in text and "client" not in text
    assert "tbl_commandes" in graph.to_mermaid(part, "real")


def test_subset_drops_outgoing_foreign_keys(config):
    part = Lineage.build(config).slice("orders", 0)
    small = config.subset(part.tables)
    assert len(small.tables) == 1
    assert all(c.references is None for _, t in small.tables.values() for c in t.columns)


def test_unknown_table(config):
    with pytest.raises(UnknownIdentifierError):
        Lineage.build(config).slice("nope")
