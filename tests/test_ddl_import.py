from pathlib import Path

import pytest
import yaml

from shadowmap.config import ShadowConfig
from shadowmap.ddl_import import draft_mapping
from shadowmap.errors import ConfigError

DUMP = (Path(__file__).parent / "fixtures" / "pg_dump.sql").read_text()


def columns(draft, table):
    tables = {t["real"]: t for s in draft.data["schemas"] for t in s["tables"]}
    return {c["real"]: c for c in tables[table]["columns"]}


def test_pg_dump_is_drafted():
    draft = draft_mapping(DUMP)
    agents, absences = columns(draft, "agents"), columns(draft, "absences")
    assert agents["matricule"] == {"real": "matricule", "fake": "c01", "type": "INTEGER", "primary_key": True}
    assert agents["nom_naissance"]["nullable"] is False
    assert agents["code_service"]["references"] == "rh.services.code_service"
    assert agents["id_manager"]["references"] == "rh.agents.matricule"
    assert agents["jeton"] == {"real": "jeton", "fake": "c08", "type": "UUID", "unique": True}
    assert agents["salaire_brut"]["type"] == "DOUBLE"
    assert columns(draft, "services")["budget_annuel"] == {
        "real": "budget_annuel", "fake": "c03", "type": "DECIMAL(12,2)",
    }  # fmt: skip
    assert [c.get("primary_key") for c in absences.values()] == [True, True, None, None]
    assert absences["matricule"]["references"] == "rh.agents.matricule"
    notes = "\n".join(draft.notes)
    assert "time zone dropped" in notes and "JSONB" in notes and "ignored" in notes
    assert agents["notes"]["type"] == "JSON"


def test_yaml_is_a_valid_config_without_ddl_noise():
    text = draft_mapping(DUMP).to_yaml()
    config = ShadowConfig.model_validate(yaml.safe_load(text))
    assert len(config.tables) == 3
    for word in ("plpgsql", "lecteur", "idx_", "sensibles"):
        assert word not in text


@pytest.mark.parametrize(
    ("ddl", "check"),
    [
        ("CREATE TABLE a (id INT PRIMARY KEY, b INT REFERENCES a)", ("a", "b", "references", "public.a.id")),
        ("CREATE TABLE a (n INT, UNIQUE (n))", ("a", "n", "unique", True)),
    ],
)
def test_inline_constraints(ddl, check):
    table, column, key, value = check
    dialect = "oracle" if "NUMBER" in ddl else "postgres"
    assert columns(draft_mapping(ddl, dialect), table)[column][key] == value


@pytest.mark.parametrize(
    ("ddl", "dialect"),
    [
        ("CREATE TABLE a (n NUMERIC(10,0) CHECK (n BETWEEN 1731 AND 9473))", "postgres"),
        ("CREATE TABLE a (n NUMBER(5) NOT NULL, CHECK (1731 < n), CHECK (n <= 9473))", "oracle"),
    ],
)
def test_check_bounds_are_reported_never_copied(ddl, dialect):
    draft = draft_mapping(ddl, dialect)
    column = columns(draft, "a")["n"]
    assert "min" not in column and "max" not in column
    text = draft.to_yaml()
    assert "1731" not in text and "9473" not in text
    assert any("1 column(s) have numeric CHECK bounds" in n for n in draft.notes)


def test_fake_names_avoid_real_names():
    draft = draft_mapping("CREATE TABLE t01 (c01 INT, x INT)")
    assert columns(draft, "t01")["c01"]["fake"] == "c02"
    assert draft.data["schemas"][0]["tables"][0]["fake"] == "t02"


def test_dangling_and_composite_references_are_reported():
    draft = draft_mapping(
        "CREATE TABLE a (x INT REFERENCES ailleurs(id), y INT, z INT, FOREIGN KEY (y, z) REFERENCES b(p, q))"
    )
    assert "references" not in columns(draft, "a")["x"]
    assert any("absent from the DDL" in n for n in draft.notes)
    assert any("composite foreign key" in n for n in draft.notes)


def test_invalid_results_are_explained():
    with pytest.raises(ConfigError, match="no CREATE TABLE"):
        draft_mapping("SELECT 1")


def test_incomplete_dumps_are_repaired():
    draft = draft_mapping(
        "CREATE TABLE a (id INT PRIMARY KEY, b INT REFERENCES b(id), code VARCHAR(5));"
        "CREATE TABLE b (id INT PRIMARY KEY, a INT REFERENCES a(id), c VARCHAR(5) REFERENCES a(code));"
        "CREATE TABLE h (id INT PRIMARY KEY, parent INT NOT NULL REFERENCES h(id), x VARCHAR(5) REFERENCES a(id),"
        " y VARCHAR(5) REFERENCES a(code))"
    )
    a, b, h = (columns(draft, n) for n in "abh")
    assert "references" in a["b"] and "references" not in b["a"]  # b -> a closes the cycle a -> b
    assert "references" not in b["c"]
    assert a["code"]["unique"] is True and h["y"]["references"] == "public.a.code"
    assert h["parent"].get("nullable", True) is True and "references" not in h["x"]
    notes = "\n".join(draft.notes)
    for part in ("closes a cycle", "marked unique", "made nullable", "type differs"):
        assert part in notes
