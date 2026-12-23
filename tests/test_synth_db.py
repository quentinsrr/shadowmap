def test_decimal_values_fit_their_precision():
    import duckdb

    from shadowmap.config import ShadowConfig
    from shadowmap.synth_db import populate

    columns = [
        {"real": "taux", "fake": "rate", "type": "DECIMAL(3,2)"},
        {"real": "note", "fake": "score", "type": "NUMERIC(4,1)", "synth": {"distribution": "normal"}},
        {"real": "nb", "fake": "n", "type": "DECIMAL(2,0)"},
    ]
    config = ShadowConfig.model_validate(
        {
            "seed": 1,
            "schemas": [
                {
                    "real": "s",
                    "fake": "s1",
                    "tables": [{"real": "t", "fake": "t01", "rows": 500, "columns": columns}],
                }
            ],
        }
    )
    con = duckdb.connect()
    populate(con, config)
    low, high, top, n = con.sql("SELECT min(rate), max(rate), max(score), max(n) FROM s1.t01").fetchall()[0]
    assert 0 <= low and high <= 9.99 and top <= 999.9 and n <= 99
