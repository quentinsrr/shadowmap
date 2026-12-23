def test_guide_words_are_never_taken_for_real_names():
    """A real table named like a word of AGENTS.md would otherwise block every workspace."""
    import re

    from shadowmap.env_guard import BOILERPLATE, _sql_words
    from shadowmap.workspace import GUIDE, ORACLE_JSON

    words = {w.lower() for w in re.findall(r"[^\W\d_]{3,}", GUIDE + ORACLE_JSON)}
    assert sorted(words - BOILERPLATE - _sql_words()) == []


def test_words_of_generated_files_are_never_taken_for_real_names(raw):
    """Keys of manifest.json, DDL words and file names: only fake names may vary in them."""
    import json
    import re

    from shadowmap.config import ShadowConfig
    from shadowmap.env_guard import BOILERPLATE, _sql_words
    from shadowmap.synth_db import schema_ddl
    from shadowmap.workspace import manifest

    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": {"a": "address"}}
    )
    config = ShadowConfig.model_validate(raw)
    fake = {w.lower() for f in config.fake_to_real for w in re.findall(r"[^\W\d_]+", f)}
    for _, table in config.tables.values():
        for c in table.columns:
            fake |= {w.lower() for v in c.values.values() for w in re.findall(r"[^\W\d_]+", v)}
    text = (
        json.dumps(manifest(config))
        + schema_ddl(config)
        + " sql mongo shadow.duckdb manifest.json AGENTS.md .env"
    )
    words = {w.lower() for w in re.findall(r"[^\W\d_]{3,}", text)} - fake
    assert sorted(words - BOILERPLATE - _sql_words()) == []


def test_oracle_json_columns_get_their_own_advice(raw):
    from shadowmap.config import ShadowConfig
    from shadowmap.workspace import ORACLE_JSON, guide

    raw["schemas"][0]["tables"][0]["columns"].append(
        {"real": "profil", "fake": "profile", "type": "JSON", "keys": {"a": "address"}}
    )
    assert ORACLE_JSON not in guide(ShadowConfig.model_validate(raw))
    raw["real_dialect"] = "oracle"
    assert ORACLE_JSON in guide(ShadowConfig.model_validate(raw))
