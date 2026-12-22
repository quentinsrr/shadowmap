import base64

import duckdb
import pytest

from shadowmap.config import ShadowConfig
from shadowmap.env_guard import LeakGuard, mock_env, real_env_values
from shadowmap.errors import ConfigError, LeakError
from shadowmap.workspace import build_workspace

REAL = "s3cr3t/value+1"


@pytest.fixture
def guard(config):
    return LeakGuard(config, {"PAYMENT_API_KEY": REAL})


def test_mock_env_is_deterministic_and_clean(config, guard):
    env = mock_env(config)
    assert env == mock_env(config)
    assert set(env) == {"DATABASE_URL", "PAYMENT_API_KEY", "WAREHOUSE_URL", "BATCH_SIZE"}
    assert guard.scan_text(str(env)) == []


@pytest.mark.parametrize(
    "text",
    [
        f"key={REAL}",
        "key=" + base64.b64encode(REAL.encode()).decode(),
        "key=s3cr3t%2Fvalue%2B1",
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "postgresql://u:pw@host/db",
        "-----BEGIN RSA PRIVATE KEY-----",
        "select * from TBL_CLIENTS",
        "old_tbl_clients_v2",
        "state was EXPEDIEE",
        "BOUTIQUE_STRIPE_KEY",
    ],
)
def test_leaks_are_found_without_being_repeated(guard, text):
    findings = guard.scan_text(text)
    assert findings
    assert all(text not in str(f) and REAL not in str(f) for f in findings)


def test_common_real_names_do_not_block_our_own_files(raw):
    raw["schemas"][1]["tables"][0]["real"] = "agents"  # a table nothing references
    guard = LeakGuard(ShadowConfig.model_validate(raw))
    assert guard.scan_text("see AGENTS.md") == []
    assert "agents" in guard.unscanned


def test_leak_inside_duckdb(guard, tmp_path):
    with duckdb.connect(str(tmp_path / "a.duckdb")) as con:
        con.execute("CREATE TABLE t AS SELECT ? AS v FROM range(5000)", [REAL])
    assert [f.kind for f in guard.scan_tree(tmp_path)] == ["real-env-value"]


def test_hostile_database_cannot_read_files_during_the_scan(guard, tmp_path):
    secret = tmp_path / "outside.txt"
    secret.write_text("x")
    (tmp_path / "ws").mkdir()
    with duckdb.connect(str(tmp_path / "ws" / "a.duckdb")) as con:
        con.execute(f"CREATE VIEW v AS SELECT content FROM read_text('{secret}')")
    with pytest.raises(LeakError, match="cannot be scanned"):
        guard.scan_tree(tmp_path / "ws")


def test_quotes_in_column_names(guard, tmp_path):
    with duckdb.connect(str(tmp_path / "a.duckdb")) as con:
        con.execute('CREATE TABLE "t""x" AS SELECT 1 AS "c""y"')
    assert guard.scan_tree(tmp_path) == []


def test_leaking_file_name_and_symlink(guard, tmp_path):
    (tmp_path / "tbl_clients.txt").write_text("x")
    (tmp_path / "link").symlink_to("/etc/hostname")
    findings = guard.scan_tree(tmp_path)
    assert {f.kind for f in findings} == {"real-name", "symlink"}
    assert "tbl_clients" not in str(findings)


def test_real_values_are_read_from_file_and_environment(config, tmp_path):
    (tmp_path / "prod.env.example").write_text("export BOUTIQUE_STRIPE_KEY='abc def'\n# c\nOTHER=1\n")
    values = real_env_values(config, tmp_path, {"BOUTIQUE_PROD_DSN": "dsn-value", "BOUTIQUE_LOT": "250"})
    assert values == {"PAYMENT_API_KEY": "abc def", "DATABASE_URL": "dsn-value"}
    with pytest.raises(ConfigError):
        real_env_values(config, tmp_path / "missing", {})


def test_workspace_is_not_published_when_a_secret_leaks(raw, tmp_path):
    raw["env"][3]["value"] = REAL
    config = ShadowConfig.model_validate(raw)
    out = tmp_path / "ws"
    with pytest.raises(LeakError) as e:
        build_workspace(config, out, tmp_path / "private", {"PAYMENT_API_KEY": REAL})
    assert REAL not in str(e.value)
    assert list(tmp_path.iterdir()) == []


def test_workspace_never_overwrites_foreign_files(config, tmp_path):
    out = tmp_path / "ws"
    out.mkdir()
    (out / "mine.txt").write_text("keep")
    with pytest.raises(ConfigError, match="not generated"):
        build_workspace(config, out, tmp_path / "private", {}, force=True)
    assert (out / "mine.txt").read_text() == "keep"
    with pytest.raises(ConfigError, match="must not contain"):
        build_workspace(config, tmp_path, tmp_path / "private", {}, force=True)
