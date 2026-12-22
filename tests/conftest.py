import copy
from pathlib import Path

import duckdb
import pytest
import yaml

from shadowmap.config import ShadowConfig, load_config
from shadowmap.rewriter import Rewriter
from shadowmap.synth_db import populate

EXAMPLE = Path(__file__).parents[1] / "examples" / "ecommerce"


@pytest.fixture(autouse=True)
def not_in_an_agent(monkeypatch):
    """The suite may run from a coding agent whose marker is configured: real-side commands would refuse."""
    monkeypatch.delenv("SHADOWMAP_AGENT_MARKERS", raising=False)


@pytest.fixture(autouse=True)
def private_user_dirs(tmp_path_factory, monkeypatch):
    """The project registry and the page server state never touch the user's real directories."""
    home = tmp_path_factory.mktemp("user")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "state"))


@pytest.fixture
def config() -> ShadowConfig:
    return load_config(EXAMPLE / "shadowmap.yaml")


@pytest.fixture
def raw() -> dict:
    """Mutable copy of the example mapping."""
    return copy.deepcopy(yaml.safe_load((EXAMPLE / "shadowmap.yaml").read_text()))


@pytest.fixture
def rewriter(config) -> Rewriter:
    return Rewriter(config)


@pytest.fixture
def queries() -> dict[str, str]:
    return {p.stem: p.read_text() for p in sorted((EXAMPLE / "sql").glob("*.sql"))}


@pytest.fixture(scope="session")
def twin():
    """The mock database, plus a twin with real names and the same data."""
    # Masked numbers change results on purpose: equivalence is measured with numbers visible.
    config = load_config(EXAMPLE / "shadowmap.yaml").model_copy(update={"mask_numbers": False})
    con = duckdb.connect()
    populate(con, config)
    for s in config.schemas:
        con.execute(f"CREATE SCHEMA {s.real}")
        for t in s.tables:
            cols = []
            for c in t.columns:
                whens = " ".join(f"WHEN '{f}' THEN '{r}'" for r, f in c.values.items())
                cols.append((f"CASE {c.fake} {whens} END" if whens else c.fake) + f" AS {c.real}")
            con.execute(f"CREATE TABLE {s.real}.{t.real} AS SELECT {', '.join(cols)} FROM {s.fake}.{t.fake}")
    yield config, con
    con.close()
