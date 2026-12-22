import pytest
from pydantic import ValidationError

from shadowmap.config import ShadowConfig


def build(raw):
    return ShadowConfig.model_validate(raw)


def customers(raw):
    return raw["schemas"][0]["tables"][0]


def test_seed_is_mandatory(raw):
    del raw["seed"]
    with pytest.raises(ValidationError, match="seed"):
        build(raw)


@pytest.mark.parametrize("side", ["real", "fake"])
def test_duplicate_column_is_a_collision(raw, side):
    cols = customers(raw)["columns"]
    cols[1][side] = cols[0][side].upper() if side == "real" else cols[0][side]
    with pytest.raises(ValidationError, match="collision"):
        build(raw)


def test_fake_name_equal_to_another_real_name(raw):
    customers(raw)["fake"] = "tbl_articles"
    with pytest.raises(ValidationError, match="collision"):
        build(raw)


def test_identity_mapping_is_allowed(raw):
    customers(raw)["columns"][1]["real"] = "email"
    assert "email" not in build(raw).sensitive_names


@pytest.mark.parametrize("name", ["select", "Bad-Name", "x_0123456789ab"])
def test_invalid_fake_names(raw, name):
    customers(raw)["fake"] = name
    with pytest.raises(ValidationError):
        build(raw)


def test_unknown_reference(raw):
    customers(raw)["columns"][3]["references"] = "boutique_prod.nope.id"
    with pytest.raises(ValidationError, match="does not exist"):
        build(raw)


def test_foreign_key_cycle(raw):
    customers(raw)["columns"].append(
        {"real": "derniere", "fake": "last_order", "type": "INTEGER",
         "references": "boutique_prod.tbl_commandes.id_commande"}
    )  # fmt: skip
    with pytest.raises(ValidationError, match="cycle"):
        build(raw)


def test_unknown_key_is_rejected(raw):
    raw["sedd"] = 1
    with pytest.raises(ValidationError):
        build(raw)
