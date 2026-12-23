import pytest
from conftest import EXAMPLE
from test_cli import project, run  # noqa: F401 - fixture

from shadowmap.config import load_config
from shadowmap.errors import UnknownIdentifierError, UnsupportedSQLError
from shadowmap.rewriter import Rewriter

MODELS = {
    "stg_clients": "{{ config(materialized='view') }}\n"
    "select id_client, courriel, segment_fidelite from {{ source('boutique_prod', 'tbl_clients') }}",
    "clients_platine": "{{ config(materialized='table', unique_key='id_client') }}\n"
    "{# private note: names the team #}\n"
    "select c.id_client, count(*) as nb_commandes\n"
    "from {{ ref('stg_clients') }} c\n"
    "join boutique_prod.tbl_commandes o on o.id_client = c.id_client\n"
    "where c.segment_fidelite = 'PLATINE'\n"
    "group by c.id_client",
}


def rewriter(models=MODELS):
    r = Rewriter(load_config(EXAMPLE / "shadowmap.yaml"))
    r.models = lambda: models
    return r


def test_models_round_trip_without_real_names():
    r = rewriter()
    stg = r.forward(MODELS["stg_clients"])
    assert "{{ source('shop', 'customers') }}" in stg and "config(materialized='view')" in stg
    model = r.forward(MODELS["clients_platine"])
    for real in ("tbl_", "id_client", "PLATINE", "private note", "stg_clients", "boutique_prod", "segment"):
        assert real not in model
    assert f"{{{{ ref('{r.file_name('stg_clients')}') }}}}" in model
    assert "unique_key='id'" in model and "c.id" in model
    back = r.reverse(model)
    assert "{{ ref('stg_clients') }}" in back and "unique_key='id_client'" in back
    assert "c.segment_fidelite = 'PLATINE'" in back and "private note" not in back
    assert r.analyze(MODELS["clients_platine"], "real")[0].reads == {("boutique_prod", "tbl_commandes")}


@pytest.mark.parametrize(
    "text, error",
    [
        ("select 1 from {{ ref('missing') }}", UnknownIdentifierError),
        ("select 1 from {{ source('boutique_prod', 'nope') }}", UnknownIdentifierError),
        ("{% if is_incremental() %}select 1{% endif %}", UnsupportedSQLError),
        ("select {{ var('day') }}", UnsupportedSQLError),
        ("select 1 from {{ this }}", UnsupportedSQLError),
        ("select 1 {{ config(materialized='table') }}", UnsupportedSQLError),
        ("{{ config(schema='finance') }} select 1", UnsupportedSQLError),
        (
            "{{ config(unique_key='nope') }} select id_client from boutique_prod.tbl_clients",
            UnsupportedSQLError,
        ),
        ("{{ ref(__import__('os')) }}", UnsupportedSQLError),
    ],
)
def test_refuses_other_jinja(text, error):
    with pytest.raises(error):
        rewriter().forward(text)


def test_cycles_are_refused():
    models = {"a": "select * from {{ ref('b') }}", "b": "select * from {{ ref('a') }}"}
    with pytest.raises(UnsupportedSQLError, match="cycle"):
        rewriter(models).forward(models["a"])


def test_dbt_project_end_to_end(project):  # noqa: F811
    private = project / "private"
    (private / "models").mkdir()
    for name, text in MODELS.items():
        (private / "models" / f"{name}.sql").write_text(text)
    cfg = private / "shadowmap.yaml"
    cfg.write_text(
        cfg.read_text().replace('queries: ["sql/*.sql"]', 'queries: ["sql/*.sql", "models/*.sql"]')
    )
    ws = project / "ws"
    run("generate", "-o", ws)
    r = rewriter()
    fake = ws / "sql" / f"{r.file_name('clients_platine')}.sql"
    assert "PASS  execution" in run("validate", "-w", ws, fake)
    fake.write_text(fake.read_text().replace("COUNT(*)", "COUNT(DISTINCT o.id)"))
    out = run("review", "-w", ws)
    assert "COUNT(DISTINCT o.id_commande)" in out and "{{ ref('stg_clients') }}" in out
    run("review", "-w", ws, "--apply", "--yes")
    assert "COUNT(DISTINCT o.id_commande)" in (private / "models" / "clients_platine.sql").read_text()
    assert "/" in run("coverage")
