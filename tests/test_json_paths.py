"""JSON keys are names: they are translated through the `keys` of their column, or refused."""

import duckdb
import pytest

from shadowmap.config import ShadowConfig
from shadowmap.env_guard import LeakGuard
from shadowmap.errors import ConfigError, ShadowmapError, UnknownIdentifierError
from shadowmap.rewriter import Rewriter
from shadowmap.synth_db import build_database


@pytest.fixture
def json_config(raw) -> ShadowConfig:
    clients = raw["schemas"][0]["tables"][0]
    clients["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON",
         "keys": {"adresse": "address", "adresse.ville": "address.city", "canal_prefere": "channel"}}
    )  # fmt: skip
    return ShadowConfig.model_validate(raw)


@pytest.mark.parametrize(
    ("dialect", "sql", "expected"),
    [
        ("postgres", "SELECT c.profil->>'canal_prefere' FROM boutique_prod.tbl_clients c", "$.channel"),
        ("postgres", "SELECT c.profil->'adresse'->>'ville' FROM boutique_prod.tbl_clients c", "city"),
        ("oracle", "SELECT JSON_VALUE(c.profil, '$.adresse.ville') FROM boutique_prod.tbl_clients c",
         "$.address.city"),
        ("duckdb", "SELECT c.profil->>'$.adresse.ville' FROM boutique_prod.tbl_clients c", "$.address.city"),
    ],
)  # fmt: skip
def test_json_keys_are_translated(json_config, dialect, sql, expected):
    rewriter = Rewriter(json_config).using(dialect)
    fake = rewriter.forward(sql)
    assert expected in fake
    assert not LeakGuard(json_config).scan_text(fake)
    back = rewriter.reverse(fake)
    assert "ville" in back or "canal_prefere" in back
    assert rewriter.forward(back) == fake


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT c.profil->>'inconnu' FROM boutique_prod.tbl_clients c",
        "SELECT c.courriel->>'adresse' FROM boutique_prod.tbl_clients c",
        "SELECT s.p->>'adresse' FROM (SELECT CAST(profil AS VARCHAR) AS p FROM boutique_prod.tbl_clients) s",
    ],
)
def test_undeclared_json_keys_are_refused(json_config, sql):
    with pytest.raises(UnknownIdentifierError) as e:
        Rewriter(json_config).using("postgres").forward(sql)
    assert "inconnu" not in str(e.value) and "adresse" not in str(e.value)


def test_json_through_a_subquery_keeps_its_keys(json_config):
    sql = "SELECT s.p->>'canal_prefere' FROM (SELECT profil AS p FROM boutique_prod.tbl_clients) s"
    assert "$.channel" in Rewriter(json_config).using("postgres").forward(sql)


@pytest.mark.parametrize(("op", "tail"), [("#>>", "->>"), ("#>", "->")])
def test_postgres_path_operators_become_chains(json_config, op, tail):
    rewriter = Rewriter(json_config).using("postgres")
    fake = rewriter.forward(f"SELECT c.profil {op} '{{adresse,ville}}' FROM boutique_prod.tbl_clients c")
    assert "address" in fake and "city" in fake and not LeakGuard(json_config).scan_text(fake)
    back = rewriter.reverse(fake)
    assert "'adresse'" in back and f"{tail} 'ville'" in back


@pytest.mark.parametrize(
    ("call", "tail"),
    [("jsonb_extract_path_text", "->>"), ("jsonb_extract_path", "->"), ("json_extract_path_text", "->>")],
)
def test_postgres_path_functions_are_translated(json_config, call, tail):
    rewriter = Rewriter(json_config).using("postgres")
    fake = rewriter.forward(f"SELECT {call}(c.profil, 'adresse', 'ville') FROM boutique_prod.tbl_clients c")
    assert "address" in fake and "city" in fake and not LeakGuard(json_config).scan_text(fake)
    back = rewriter.reverse(fake)
    assert "adresse" in back and "ville" in back


def test_path_functions_with_indexes_are_refused(json_config):
    with pytest.raises(ShadowmapError):
        Rewriter(json_config).using("postgres").forward(
            "SELECT jsonb_extract_path_text(c.profil, 'adresse', '0') FROM boutique_prod.tbl_clients c"
        )


@pytest.mark.parametrize(
    "path",
    ["'{adresse,0}'", "'{}'", "'{inconnu}'", "'{\"adresse\"}'"],
)
def test_other_json_forms_stay_refused(json_config, path):
    with pytest.raises(ShadowmapError):
        Rewriter(json_config).using("postgres").forward(
            f"SELECT c.profil #>> {path} FROM boutique_prod.tbl_clients c"
        )


def test_mock_json_holds_the_fake_keys(json_config, tmp_path):
    build_database(json_config, tmp_path / "s.duckdb")
    sql = (
        Rewriter(json_config)
        .using("duckdb")
        .forward("SELECT c.profil->>'$.adresse.ville' AS v FROM boutique_prod.tbl_clients c")
    )
    with duckdb.connect(str(tmp_path / "s.duckdb")) as con:
        values = [r[0] for r in con.execute(sql).fetchall()]
    assert values and all(v is None or v.startswith("city_") for v in values)


@pytest.mark.parametrize(
    "keys",
    [{"a": "x", "a.b": "y.z"}, {"a.b": "x"}, {"a": "x", "b": "x"}],
)
def test_bad_key_declarations_are_refused(raw, keys):
    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": keys}
    )
    with pytest.raises((ConfigError, ValueError)):
        ShadowConfig.model_validate(raw)


def test_keys_need_a_json_column(raw):
    raw["schemas"][0]["tables"][0]["columns"][1]["keys"] = {"a": "x"}
    with pytest.raises(ValueError):
        ShadowConfig.model_validate(raw)


def test_manifest_lists_the_fake_keys(json_config):
    from shadowmap.workspace import manifest

    text = str(manifest(json_config))
    assert "address.city" in text and "adresse" not in text


def test_renaming_in_the_page_keeps_the_keys(raw, tmp_path):
    import yaml

    from shadowmap.mapping_file import MappingFile

    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": {"canal": "channel"}}
    )
    path = tmp_path / "shadowmap.yaml"
    path.write_text(yaml.safe_dump(raw))
    mapping = MappingFile(path)
    row = next(r for r in mapping.rows()["rows"] if r["real"] == "profil")
    mapping.rename([{"path": row["path"], "fake": "prefs"}], mapping.read()[1])
    column = yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"][-1]
    assert column["fake"] == "prefs" and column["keys"] == {"canal": "channel"}


def test_json_keys_are_rows_of_the_page(raw, tmp_path):
    import yaml

    from shadowmap.mapping_file import MappingFile

    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON",
         "keys": {"adresse": "address", "adresse.ville": "address.city", "canal": "channel"}}
    )  # fmt: skip
    path = tmp_path / "shadowmap.yaml"
    path.write_text(yaml.safe_dump(raw))
    mapping = MappingFile(path)
    keys = {r["real"]: r for r in mapping.rows()["rows"] if r["kind"] == "json key"}
    assert set(keys) == {"adresse", "adresse.ville", "canal"}
    assert keys["canal"]["scope"] == "boutique_prod.tbl_clients.profil"
    mapping.rename([{"path": keys["adresse"]["path"], "fake": "place"}], mapping.read()[1])
    saved = yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"][-1]["keys"]
    assert saved == {"adresse": "place", "adresse.ville": "place.city", "canal": "channel"}
    csv = mapping.export_csv().replace("canal,channel", "canal,via")
    assert mapping.import_csv(csv, mapping.read()[1]) == 1
    assert (
        yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"][-1]["keys"]["canal"] == "via"
    )


@pytest.mark.parametrize("parent_first", [True, False])
def test_renaming_parent_and_child_together(raw, tmp_path, parent_first):
    import yaml

    from shadowmap.mapping_file import MappingFile

    raw["schemas"][0]["tables"][0]["columns"].append(
        {
            "real": "profil",
            "fake": "profile",
            "type": "JSON",
            "keys": {"adresse": "address", "adresse.ville": "address.city"},
        }
    )
    path = tmp_path / "shadowmap.yaml"
    path.write_text(yaml.safe_dump(raw))
    mapping = MappingFile(path)
    keys = {r["real"]: r for r in mapping.rows()["rows"] if r["kind"] == "json key"}
    changes = [
        {"path": keys["adresse"]["path"], "fake": "k01"},
        {"path": keys["adresse.ville"]["path"], "fake": "address.k01"},
    ]
    mapping.rename(changes if parent_first else changes[::-1], mapping.read()[1])
    saved = yaml.safe_load(path.read_text())["schemas"][0]["tables"][0]["columns"][-1]["keys"]
    assert saved == {"adresse": "k01", "adresse.ville": "k01.k01"}


@pytest.mark.parametrize(
    ("dialect", "sql", "translated"),
    [
        ("mysql", "SELECT c.profil->>'$.adresse.ville' FROM boutique_prod.tbl_clients c", True),
        ("mysql", "SELECT JSON_EXTRACT(c.profil, '$.adresse') FROM boutique_prod.tbl_clients c", True),
        ("sqlite", "SELECT json_extract(c.profil, '$.adresse.ville') FROM boutique_prod.tbl_clients c", True),
        (
            "bigquery",
            "SELECT JSON_VALUE(c.profil, '$.adresse.ville') FROM boutique_prod.tbl_clients c",
            False,
        ),
        ("snowflake", "SELECT c.profil:adresse.ville FROM boutique_prod.tbl_clients c", False),
    ],
)
def test_json_paths_by_dialect(json_config, dialect, sql, translated):
    rewriter = Rewriter(json_config).using(dialect)
    if not translated:
        with pytest.raises(ShadowmapError):
            rewriter.forward(sql)
        return
    fake = rewriter.forward(sql)
    assert "address" in fake and not LeakGuard(json_config).scan_text(fake)
    assert "adresse" in rewriter.reverse(fake)


def test_an_unknown_json_key_suggests_a_close_one_of_the_same_side(raw):
    from shadowmap.config import ShadowConfig
    from shadowmap.errors import UnknownIdentifierError
    from shadowmap.rewriter import Rewriter

    raw["schemas"][0]["tables"][0]["columns"].append(
        {
            "real": "profil",
            "fake": "profile",
            "type": "JSON",
            "keys": {"adresse": "address", "adresse.ville": "address.city"},
        }
    )
    rewriter = Rewriter(ShadowConfig.model_validate(raw))
    with pytest.raises(UnknownIdentifierError, match="did you mean 'city'") as err:
        rewriter.reverse("SELECT c.profile->'address'->>'cty' FROM shop.customers c")
    assert "ville" not in str(err.value)
