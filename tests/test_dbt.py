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


INCREMENTAL = (
    "{{ config(materialized='incremental', unique_key='id_commande') }}\n"
    "select id_commande, id_client, passee_le from {{ source('boutique_prod', 'tbl_commandes') }}\n"
    "where statut_commande <> 'ANNULEE'\n"
    "{% if is_incremental() %}\n"
    "  and passee_le > (select max(passee_le) from {{ this }})\n"
    "{% endif %}"
)


def test_incremental_models_round_trip():
    r = rewriter({**MODELS, "orders_inc": INCREMENTAL})
    fake = r.forward(INCREMENTAL)
    assert "{% if is_incremental() %}\nAND" in fake and "{{ this }}" in fake and "{% endif %}" in fake
    for real in ("id_commande", "passee_le", "ANNULEE", "tbl_commandes"):
        assert real not in fake
    back = r.reverse(fake)
    assert "{% if is_incremental() %}\nAND passee_le > (" in back and "FROM {{ this }}" in back
    assert "unique_key='id_commande'" in back
    no_where = INCREMENTAL.replace("where statut_commande <> 'ANNULEE'\n", "").replace(
        "  and passee_le", "  where passee_le"
    )
    fake = r.forward(no_where)
    assert "{% if is_incremental() %}\nWHERE" in fake
    assert "{% if is_incremental() %}\nWHERE passee_le" in r.reverse(fake)


@pytest.mark.parametrize(
    "block",
    [
        "group by id_commande",
        "where passee_le > (select max(passee_le) from {{ this }})",  # a second WHERE
        "or passee_le > (select max(passee_le) from {{ this }})",
        "and passee_le > (select max(nope) from {{ this }})",
    ],
)
def test_incremental_blocks_that_are_not_one_filter_are_refused(block):
    text = INCREMENTAL.replace("  and passee_le > (select max(passee_le) from {{ this }})", block)
    with pytest.raises((UnsupportedSQLError, UnknownIdentifierError)):
        rewriter({**MODELS, "x": text}).forward(text)


def test_incremental_model_runs_on_mocks(project):  # noqa: F811
    private = project / "private"
    (private / "models").mkdir()
    (private / "models" / "orders_inc.sql").write_text(INCREMENTAL)
    cfg = private / "shadowmap.yaml"
    cfg.write_text(
        cfg.read_text().replace('queries: ["sql/*.sql"]', 'queries: ["sql/*.sql", "models/*.sql"]')
    )
    ws = project / "ws"
    run("generate", "-o", ws)
    fake = ws / "sql" / f"{rewriter().file_name('orders_inc')}.sql"
    assert "PASS  execution" in run("validate", "-w", ws, fake)


PROPERTIES = """version: 2
models:
  - name: clients_platine
    description: Platinum clients of the loyalty team
    columns:
      - name: id_client
        description: Client key
        tests: [unique, not_null, {relationships: {to: "ref('stg_clients')", field: id_client}}]
      - name: nb_commandes
        data_type: bigint
  - name: stg_clients
    columns:
      - name: segment_fidelite
        tests:
          - accepted_values: {values: [PLATINE, CUIVRE], severity: warn}
"""


def test_property_files_round_trip():
    r = rewriter()
    props = r.using("dbt")
    fake = props.forward(PROPERTIES)
    for real in ("clients_platine", "id_client", "PLATINE", "Platinum", "loyalty", "segment"):
        assert real not in fake
    assert "unique" in fake and "accepted_values" in fake and "bigint" in fake
    assert f"ref('{r.file_name('stg_clients')}')" in fake
    import yaml

    assert yaml.safe_load(props.reverse(fake)) == yaml.safe_load(PROPERTIES)


@pytest.mark.parametrize(
    "change",
    [
        ("tests: [unique, not_null,", "tests: [dbt_utils.at_least_one, not_null,"),
        ("- name: nb_commandes", "- name: secret_column"),
        ("version: 2\n", "version: 2\nseeds: []\n"),
        ("- name: stg_clients", "- name: unknown_model"),
        ("data_type: bigint", "data_type: bigint; drop table x"),
    ],
)
def test_property_files_refuse_unknown_content(change):
    with pytest.raises((UnsupportedSQLError, UnknownIdentifierError)):
        rewriter().using("dbt").forward(PROPERTIES.replace(*change))


def test_property_files_in_a_project(project):  # noqa: F811
    private = project / "private"
    (private / "models").mkdir()
    for name, text in MODELS.items():
        (private / "models" / f"{name}.sql").write_text(text)
    (private / "models" / "_models.yml").write_text(PROPERTIES)
    cfg = private / "shadowmap.yaml"
    cfg.write_text(
        cfg.read_text().replace(
            'queries: ["sql/*.sql"]', 'queries: ["sql/*.sql", "models/*.sql", "models/*.yml"]'
        )
    )
    ws = project / "ws"
    run("generate", "-o", ws)
    fake = ws / "sql" / f"{rewriter().file_name('_models')}.yml"
    assert "PASS  translation" in run("validate", "-w", ws, fake)
    import yaml

    doc = yaml.safe_load(fake.read_text())
    doc["models"][0]["columns"][1]["tests"] = ["not_null"]
    fake.write_text(yaml.safe_dump(doc, sort_keys=False))
    out = run("review", "-w", ws)
    assert "_models.yml" in out and "+    - not_null" in out
    run("review", "-w", ws, "--apply", "--yes")
    assert "Platinum clients" in (private / "models" / "_models.yml").read_text()


SOURCES = """version: 2
sources:
  - name: erp
    schema: boutique_prod
    description: ERP extract
    freshness: {warn_after: {count: 12, period: hour}}
    tables:
      - name: clients
        identifier: tbl_clients
        loaded_at_field: date_inscription
        columns:
          - name: id_client
            tests: [unique, not_null]
          - name: segment_fidelite
            tests: [{accepted_values: {values: [PLATINE]}}]
"""


def test_sources_blocks_round_trip():
    from shadowmap.config import ShadowConfig

    base = load_config(EXAMPLE / "shadowmap.yaml")
    data = base.model_dump()
    data["dbt_sources"] = {"erp.clients": "boutique_prod.tbl_clients"}
    r = Rewriter(ShadowConfig.model_validate(data))
    r.models = lambda: MODELS
    props = r.using("dbt")
    fake = props.forward(SOURCES)
    for real in (
        "erp",
        "boutique_prod",
        "tbl_clients",
        "clients",
        "date_inscription",
        "PLATINE",
        "ERP extract",
    ):
        assert real not in fake, real
    import yaml

    doc = yaml.safe_load(fake)
    assert doc["sources"][0]["name"] == "shop" and doc["sources"][0]["tables"][0]["name"] == "customers"
    assert yaml.safe_load(props.reverse(fake)) == yaml.safe_load(SOURCES)
    # without dbt_sources the source name cannot be told from the schema
    with pytest.raises(UnsupportedSQLError, match="dbt_sources"):
        rewriter().using("dbt").forward(SOURCES)


def test_an_unknown_ref_suggests_a_close_fake_model():
    r = rewriter()
    fake = r.file_name("stg_clients")
    r.forward(MODELS["clients_platine"])
    with pytest.raises(UnknownIdentifierError, match=f"did you mean '{fake}'") as err:
        r.reverse("select 1 from {{ ref('" + fake[:-1] + "') }}")
    assert "stg_clients" not in str(err.value)


def test_an_error_in_a_referenced_real_model_names_nothing():
    r = rewriter({"stg_clients": "select id_client from {{ ref('stg_clientz_secret') }}"})
    fake = r.file_name("stg_clients")
    with pytest.raises(UnsupportedSQLError) as err:
        r.reverse("select id from {{ ref('" + fake + "') }}")
    assert "secret" not in str(err.value) and "stg_" not in str(err.value)
