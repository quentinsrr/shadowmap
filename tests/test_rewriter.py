import pytest
from conftest import EXAMPLE
from sqlglot import exp

from shadowmap.config import ShadowConfig
from shadowmap.errors import (
    AmbiguousIdentifierError,
    CollisionError,
    UnknownIdentifierError,
    UnsupportedSQLError,
)
from shadowmap.pseudonyms import PseudonymStore
from shadowmap.rewriter import Rewriter

P = "boutique_prod"

ROUND_TRIP = {
    "alias": f"SELECT c.courriel AS mail_perso FROM {P}.tbl_clients AS c WHERE c.id_client = 3 ORDER BY mail_perso",
    "qualified": f"SELECT {P}.tbl_clients.courriel, tbl_clients.id_client FROM {P}.tbl_clients",
    "unqualified_table": "SELECT courriel FROM tbl_clients",
    "star": f"SELECT t.* FROM (SELECT * FROM {P}.tbl_articles) AS t WHERE t.prix_achat_ht > 10",
    "cte_columns": f"WITH a(cle, montant) AS (SELECT id_commande, montant_ttc FROM {P}.tbl_lignes) "
    "SELECT cle, SUM(montant) AS somme FROM a GROUP BY cle",
    "nested_cte": f"WITH a AS (SELECT id_client FROM {P}.tbl_clients), b AS (SELECT id_client FROM a) "
    "SELECT b.id_client FROM b",
    "recursive": f"WITH RECURSIVE arbre AS (SELECT id_client, id_parrain, 1 AS niveau FROM {P}.tbl_clients "
    f"WHERE id_parrain IS NULL UNION ALL SELECT f.id_client, f.id_parrain, a.niveau + 1 FROM {P}.tbl_clients AS f "
    "JOIN arbre AS a ON f.id_parrain = a.id_client) SELECT niveau, COUNT(*) AS nb FROM arbre GROUP BY niveau",
    "correlated": f"SELECT c.courriel FROM {P}.tbl_clients AS c WHERE (SELECT COUNT(*) FROM {P}.tbl_commandes AS o "
    "WHERE o.id_client = c.id_client) > 2",
    "union": f"SELECT id_client FROM {P}.tbl_clients UNION SELECT id_client FROM {P}.tbl_commandes ORDER BY id_client",
    "window": f"SELECT id_commande, LAG(passee_le) OVER w AS precedente FROM {P}.tbl_commandes "
    "WINDOW w AS (PARTITION BY id_client ORDER BY passee_le)",
    "using": f"SELECT l.qte FROM {P}.tbl_lignes AS l JOIN (SELECT id_article FROM {P}.tbl_lignes) AS z USING (id_article)",
    "values": f"SELECT id_client FROM {P}.tbl_clients WHERE segment_fidelite IN ('PLATINE', 'CUIVRE') "
    "AND courriel LIKE '%@societe.fr'",
    "quoted_alias": f'SELECT courriel AS "Adresse Privee" FROM {P}.tbl_clients ORDER BY "Adresse Privee"',
    "regex_flags": f"SELECT REGEXP_REPLACE(courriel, 'client.*', '', 'g') FROM {P}.tbl_clients",
    "parameter": f"SELECT courriel FROM {P}.tbl_clients WHERE id_client = :cle_secrete",
    "update": f"UPDATE {P}.tbl_commandes SET statut_commande = 'ANNULEE' WHERE id_commande = 4",
    "delete": f"DELETE FROM {P}.tbl_lignes WHERE qte > 7",
    "insert_values": f"INSERT INTO {P}.tbl_clients (id_client, segment_fidelite) VALUES (999, 'PLATINE')",
    "merge": f"MERGE INTO {P}.tbl_articles AS a USING (SELECT id_article, MAX(montant_ttc) AS prix FROM "
    f"{P}.tbl_lignes GROUP BY id_article) AS s ON a.id_article = s.id_article "
    "WHEN MATCHED THEN UPDATE SET prix_achat_ht = s.prix",
}


@pytest.mark.parametrize("sql", ROUND_TRIP.values(), ids=ROUND_TRIP)
def test_round_trip(rewriter, sql):
    fake = rewriter.forward(sql)
    real = rewriter.reverse(fake)
    # Going through DuckDB may make defaults explicit (NULLS ordering): compare in that same form.
    reference = rewriter.normalize(rewriter.normalize(sql))
    assert real.replace(" NULLS FIRST", "").replace(" NULLS LAST", "") == reference
    assert rewriter.forward(real) == fake


def test_fixtures_round_trip(rewriter, queries):
    for sql in queries.values():
        assert rewriter.reverse(rewriter.forward(sql)) == rewriter.normalize(sql)


def test_forward_hides_names_comments_and_literals(rewriter, queries):
    for sql in queries.values():
        out = rewriter.forward(sql).lower()
        for word in ("client", "commande", "fidelite", "montant", "annulee", "filleul", "rang ", "--"):
            assert word not in out


# These queries need disambiguation after translation: several real names share the fake name "id".
SEMANTIC = [
    f"SELECT id_client, id_commande FROM {P}.tbl_commandes ORDER BY id_commande",
    f"SELECT passee_le, courriel FROM {P}.tbl_commandes JOIN {P}.tbl_clients "
    "ON tbl_commandes.id_client = tbl_clients.id_client ORDER BY id_commande",
    f"SELECT c.id_client, o.id_commande FROM {P}.tbl_clients c JOIN {P}.tbl_commandes o ON o.id_client = c.id_client "
    "ORDER BY 1, 2",
    f"WITH j AS (SELECT c.id_client, o.id_commande FROM {P}.tbl_clients c JOIN {P}.tbl_commandes o "
    "ON o.id_client = c.id_client) SELECT j.id_client, MAX(j.id_commande) m FROM j GROUP BY 1 ORDER BY 1",
    f"SELECT courriel FROM {P}.tbl_clients c WHERE EXISTS (SELECT 1 FROM {P}.tbl_articles a "
    "WHERE id_client = a.id_article) ORDER BY courriel",
    f"SELECT courriel FROM {P}.tbl_clients WHERE segment_fidelite = 'ARGENTE' ORDER BY courriel",
]


@pytest.mark.parametrize("sql", SEMANTIC)
def test_translation_preserves_results(twin, sql):
    config, con = twin
    rewriter = Rewriter(config)
    fake = rewriter.forward(sql)
    expected = con.execute(sql).fetchall()
    assert expected
    assert [tuple(r) for r in con.execute(fake).fetchall()] == expected
    assert con.execute(rewriter.reverse(fake)).fetchall() == expected


def test_example_queries_preserve_results(twin, queries):
    config, con = twin
    rewriter = Rewriter(config)
    tiers = {f: r for r, f in config.schemas[0].tables[0].columns[2].values.items()}
    for name in ("monthly_revenue", "top_customers"):
        mock = con.execute(rewriter.forward(queries[name])).fetchall()
        real = con.execute(queries[name]).fetchall()
        assert real
        assert sorted(tuple(tiers.get(v, v) for v in r) for r in mock) == sorted(real)


@pytest.mark.parametrize(
    ("sql", "hidden"),
    [
        (
            f"SELECT qte FROM {P}.tbl_lignes WHERE montant_ttc > 1234.56 AND qte IN (7, 8)",
            ["1234.56", "7", "8"],
        ),
        (f"SELECT CASE WHEN qte > 5 THEN 42 ELSE 0 END AS c FROM {P}.tbl_lignes", ["5", "42"]),
        (f"INSERT INTO {P}.tbl_clients (id_client) VALUES (987654)", ["987654"]),
        (f"SELECT qte FROM {P}.tbl_lignes WHERE qte BETWEEN -3 AND 3", ["3"]),
    ],
)
def test_numbers_compared_to_data_are_masked(rewriter, sql, hidden):
    fake = rewriter.forward(sql)
    found = {n.this for n in rewriter.parse(fake, "fake")[0].find_all(exp.Literal) if not n.is_string}
    assert not found & set(hidden)
    assert rewriter.reverse(fake) == rewriter.normalize(sql)


def test_technical_numbers_stay(rewriter):
    sql = f"SELECT SUBSTR(courriel, 1, 3), ROUND(id_client / 2, 1) FROM {P}.tbl_clients ORDER BY 1 LIMIT 10"
    fake = " ".join(rewriter.forward(sql).split())
    assert "SUBSTRING(email, 1, 3)" in fake and "ROUND(id / 2, 1)" in fake and "LIMIT 10" in fake


def test_oracle_specifics(config):
    oracle = Rewriter(config.model_copy(update={"real_dialect": "oracle"}))
    assert "LIMIT 5" in oracle.forward("SELECT courriel FROM tbl_clients WHERE ROWNUM <= 5")
    # With ORDER BY, ROWNUM filters before sorting: it is not a LIMIT, so it is refused rather than changed.
    with pytest.raises(UnknownIdentifierError, match="ROWNUM"):
        oracle.forward("SELECT courriel FROM tbl_clients WHERE ROWNUM <= 5 ORDER BY courriel")
    back = " ".join(oracle.reverse("SELECT LOCALTIMESTAMP AS t, 1 AS u").split())
    assert back.startswith("SELECT SYSDATE AS t") and back.endswith("FROM DUAL;")


def test_dialect_gaps_are_refused(config):
    oracle = Rewriter(config.model_copy(update={"real_dialect": "oracle"}))
    assert "TRUNC(passee_le, 'MM')" in oracle.reverse(
        "SELECT DATE_TRUNC('month', ordered_at) AS m FROM shop.orders"
    )
    with pytest.raises(UnsupportedSQLError, match="cannot express"):
        oracle.reverse("SELECT DATE_TRUNC('second', ordered_at) FROM shop.orders")
    with pytest.raises(UnsupportedSQLError, match="has no function"):
        oracle.reverse("SELECT LIST_VALUE(1, 2) FROM shop.orders")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT courriel FROM tbl_clients WHERE id_client = :1 AND date_inscription >= DATE '2024-01-01'",
        "SELECT TO_CHAR(date_inscription, 'DD/MM/YYYY HH24:MI') FROM tbl_clients",
        "SELECT NVL(id_parrain, 0), TRUNC(date_inscription) FROM tbl_clients FETCH FIRST 5 ROWS ONLY",
        "SELECT DBMS_LOB.GETLENGTH(courriel), DBMS_LOB.SUBSTR(courriel, 10, 2) FROM tbl_clients",
        "SELECT TRUNC(date_inscription, 'MM') AS m, COUNT(*) FROM tbl_clients GROUP BY TRUNC(date_inscription, 'MM')",
        "SELECT SYSDATE FROM DUAL",
        "SELECT COUNT(*) FROM tbl_clients WHERE ROWNUM = 1",
        "SELECT courriel FROM tbl_clients WHERE id_client > 3 AND ROWNUM <= 5",
        "DELETE FROM tbl_lignes WHERE TRUNC(date_maj) < TRUNC(SYSDATE) - :days",
    ],
)
def test_oracle_round_trip(config, raw, sql):
    if "date_maj" in sql:
        raw["schemas"][0]["tables"][3]["columns"].append(
            {"real": "date_maj", "fake": "updated_at", "type": "DATE"}
        )
        config = ShadowConfig.model_validate(raw)
    """Some Oracle idioms come back in a standard form (NVL as COALESCE): same meaning, valid Oracle."""
    oracle = Rewriter(config.model_copy(update={"real_dialect": "oracle"}))
    real = oracle.reverse(oracle.forward(sql))
    assert oracle._same(real, oracle.parse(sql, "real")[0], "real")
    assert oracle.reverse(oracle.forward(real)) == real
    assert "AT TIME ZONE" not in real and "ROWNUM" not in oracle.forward(sql)


def test_agent_query_is_reversed(rewriter):
    out = rewriter.reverse(
        "WITH big AS (SELECT o.customer_id, SUM(i.amount) AS spent FROM shop.orders o "
        "JOIN shop.order_items i ON i.order_id = o.id WHERE o.state = 'shipped' GROUP BY 1) "
        "SELECT c.email, big.spent FROM big JOIN shop.customers c ON c.id = big.customer_id"
    )
    for part in (
        "boutique_prod.tbl_commandes",
        "o.id_client",
        "i.montant_ttc",
        "'EXPEDIEE'",
        "big.id_client",
    ):
        assert part in out


@pytest.mark.parametrize(
    ("sql", "error"),
    [
        (f"SELECT inconnue FROM {P}.tbl_clients", UnknownIdentifierError),
        ("SELECT 1 FROM autre.tbl_clients", UnknownIdentifierError),
        (f"SELECT ma_fonction(qte) FROM {P}.tbl_lignes", UnknownIdentifierError),
        (
            f"SELECT id_client FROM {P}.tbl_clients a JOIN {P}.tbl_commandes b ON TRUE",
            AmbiguousIdentifierError,
        ),
        (f"SELECT 1 FROM {P}.tbl_lignes JOIN {P}.tbl_commandes USING (id_commande)", CollisionError),
        (f"ALTER TABLE {P}.tbl_clients DROP COLUMN courriel", UnsupportedSQLError),
        (f"DROP TABLE {P}.tbl_clients", UnsupportedSQLError),
        (f"CREATE TABLE {P}.tbl_clients (a INT)", UnsupportedSQLError),
        ("SELECT * FROM {{ ref('tbl_clients') }}", None),
        ("SELECT FROM WHERE (", UnsupportedSQLError),
        ("", UnsupportedSQLError),
        (f"SELECT 1 FROM {P}.tbl_clients NATURAL JOIN {P}.tbl_commandes", UnsupportedSQLError),
        (f"SELECT courriel -> 'nom_secret' FROM {P}.tbl_clients", UnknownIdentifierError),
        # Constructs lost or altered between dialects
        (f"SELECT * EXCEPT (prix_achat_ht) FROM {P}.tbl_articles", UnsupportedSQLError),
        (f"SELECT courriel FROM {P}.tbl_clients FOR UPDATE", UnsupportedSQLError),
        (
            f"CREATE TABLE pilotage.ca_mensuel WITH (o='x') AS SELECT 1 AS ca_ttc FROM {P}.tbl_clients",
            UnsupportedSQLError,
        ),
        # Free text hidden in a technical literal
        (f"SELECT TO_CHAR(passee_le, 'YYYY \"client secret\"') FROM {P}.tbl_commandes", UnsupportedSQLError),
        (f"SELECT passee_le AT TIME ZONE 'client_secret' FROM {P}.tbl_commandes", UnsupportedSQLError),
    ],
)
def test_fails_closed(rewriter, sql, error):
    from shadowmap.errors import ShadowmapError

    with pytest.raises(error or ShadowmapError):
        rewriter.forward(sql)


def test_unqualified_table_in_two_schemas(raw):
    raw["schemas"][1]["tables"][0]["real"] = "tbl_clients"
    rewriter = Rewriter(ShadowConfig.model_validate(raw))
    with pytest.raises(AmbiguousIdentifierError):
        rewriter.forward("SELECT 1 FROM tbl_clients")


def test_pseudonyms_survive_through_the_store(config, tmp_path):
    sql = f"SELECT courriel AS adresse_privee FROM {P}.tbl_clients WHERE courriel = 'a@b.fr'"
    first = Rewriter(config, PseudonymStore(tmp_path / "s.json"))
    fake = first.forward(sql)
    first.store.save()
    assert (tmp_path / "s.json").stat().st_mode & 0o077 == 0
    assert "adresse_privee" in Rewriter(config, PseudonymStore.load(tmp_path / "s.json")).reverse(fake)
    with pytest.raises(UnknownIdentifierError, match="store"):
        Rewriter(config).reverse(fake)


def test_an_unknown_column_suggests_a_close_name_of_the_same_side():
    from shadowmap.config import load_config
    from shadowmap.errors import UnknownIdentifierError

    rewriter = Rewriter(load_config(EXAMPLE / "shadowmap.yaml"))
    with pytest.raises(UnknownIdentifierError, match="did you mean 'courriel'"):
        rewriter.forward("SELECT courriell FROM boutique_prod.tbl_clients")
    with pytest.raises(UnknownIdentifierError, match="did you mean 'email'") as err:
        rewriter.reverse("SELECT c.emial FROM shop.customers c")
    assert "courriel" not in str(err.value)
    with pytest.raises(UnknownIdentifierError, match="did you mean 'shop.customers'") as err:
        rewriter.reverse("SELECT 1 FROM shop.customer")
    assert "tbl_clients" not in str(err.value)


def test_an_unknown_function_suggests_a_close_one():
    from shadowmap.config import load_config
    from shadowmap.errors import UnknownIdentifierError

    rewriter = Rewriter(load_config(EXAMPLE / "shadowmap.yaml"))
    with pytest.raises(UnknownIdentifierError, match="did you mean 'length'"):
        rewriter.reverse("SELECT lenght(email) FROM shop.customers")


def test_a_failure_inside_the_round_trip_check_names_nothing(monkeypatch):
    from shadowmap.config import load_config
    from shadowmap.errors import UnknownIdentifierError, UnsupportedSQLError

    rewriter = Rewriter(load_config(EXAMPLE / "shadowmap.yaml"))
    step = rewriter._step

    def failing(tree, direction, store, **kwargs):
        if direction == "forward":  # the real side of the agent's query
            raise UnknownIdentifierError("column 'courriel' is not declared")
        return step(tree, direction, store, **kwargs)

    monkeypatch.setattr(rewriter, "_step", failing)
    with pytest.raises(UnsupportedSQLError) as err:
        rewriter.reverse("SELECT email FROM shop.customers")
    assert "courriel" not in str(err.value)
