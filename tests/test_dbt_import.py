import json

import yaml
from test_cli import run

from shadowmap.config import ShadowConfig
from shadowmap.rewriter import Rewriter


def dbt_project(root):
    target = root / "target"
    target.mkdir(parents=True)
    manifest = {
        "metadata": {"adapter_type": "snowflake"},
        "sources": {
            "source.shop.erp.customers": {"source_name": "erp", "name": "customers", "schema": "RAW_ERP"},
            "source.shop.raw_erp.orders": {"source_name": "raw_erp", "name": "orders", "schema": "RAW_ERP"},
        },
        "nodes": {
            "model.shop.stg": {"resource_type": "model", "original_file_path": "models/staging/stg.sql"}
        },
    }
    catalog = {
        "sources": {
            "source.shop.erp.customers": {
                "metadata": {"schema": "RAW_ERP", "name": "CUSTOMERS"},
                "columns": {
                    "ID": {"name": "ID", "type": "NUMBER(38,0)", "index": 1},
                    "EMAIL": {"name": "EMAIL", "type": "VARCHAR(256)", "index": 2},
                    "SIGNED_UP": {"name": "SIGNED_UP", "type": "TIMESTAMP_NTZ", "index": 3},
                },
            },  # fmt: skip
            "source.shop.raw_erp.orders": {
                "metadata": {"schema": "RAW_ERP", "name": "ORDERS"},
                "columns": {
                    "ID": {"name": "ID", "type": "NUMBER(38,0)", "index": 1},
                    "CUSTOMER_ID": {"name": "CUSTOMER_ID", "type": "NUMBER(38,0)", "index": 2},
                },
            },  # fmt: skip
        }
    }
    (target / "manifest.json").write_text(json.dumps(manifest))
    (target / "catalog.json").write_text(json.dumps(catalog))
    (root / "models" / "staging").mkdir(parents=True)
    (root / "models" / "staging" / "stg.sql").write_text(
        "select c.email, count(o.id) as orders\n"
        "from {{ source('erp', 'customers') }} c join {{ source('raw_erp', 'orders') }} o on o.customer_id = c.id\n"
        "group by c.email"
    )


def test_import_dbt_drafts_sources_and_models(tmp_path, monkeypatch):
    dbt_project(tmp_path / "shop")
    monkeypatch.chdir(tmp_path)
    out = run("import-dbt", tmp_path / "shop")
    assert "snowflake" in out
    data = yaml.safe_load((tmp_path / "shadowmap.yaml").read_text())
    config = ShadowConfig.model_validate(data)
    assert config.real_dialect == "snowflake" and config.dbt_sources == {"erp.customers": "raw_erp.customers"}
    assert data["queries"][0]["path"].endswith("models/**/*.sql")
    r = Rewriter(config)
    model = (tmp_path / "shop" / "models" / "staging" / "stg.sql").read_text()
    r.models = lambda: {"stg": model}
    fake = r.forward(model)
    assert "erp" not in fake and "customers" not in fake and "{{ source('s1', " in fake
    back = r.reverse(fake)
    assert "{{ source('erp', 'customers') }}" in back and "{{ source('raw_erp', 'orders') }}" in back
    assert "already in the mapping" in run("import-dbt", tmp_path / "shop", code=2)
