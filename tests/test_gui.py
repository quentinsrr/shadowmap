import http.client
import json
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from test_cli import project, run  # noqa: F401 - project is a fixture

from shadowmap.gui import Gui
from shadowmap.mapping_file import name_warnings
from shadowmap.projects import Registry

FIXTURES = Path(__file__).parent / "fixtures"
ORACLE_DDL = """
CREATE TABLE PAIE.BULLETINS (
  ID_BULLETIN NUMBER(10) NOT NULL PRIMARY KEY,
  MATRICULE NUMBER(10) NOT NULL,
  NET_A_PAYER NUMBER(12,2),
  COMMENTAIRE NCLOB
);
"""


@pytest.fixture
def served(project):  # noqa: F811
    ws = project / "ws"
    run("generate", "-o", ws)
    config = project / "private" / "shadowmap.yaml"
    registry = Registry()
    registry.add("demo", config, ws)
    gui = Gui(registry)
    server = gui.server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(
        path, body=None, token=gui.token, host=f"127.0.0.1:{port}", kind="application/json", name="demo"
    ):
        con = http.client.HTTPConnection("127.0.0.1", port)
        headers = {"Host": host}
        if token:
            headers["X-Shadowmap-Token"] = token
        if name:
            headers["X-Shadowmap-Project"] = quote(name)
        if body is not None:
            headers["Content-Type"] = kind
        payload = json.dumps(body) if body is not None else None
        con.request("POST" if body is not None else "GET", path, payload, headers)
        r = con.getresponse()
        data = r.read()
        return r.status, (json.loads(data) if r.getheader("Content-Type") == "application/json" else data)

    call.token, call.port = gui.token, port
    yield call, ws, config
    server.shutdown()
    server.server_close()


def test_token_host_and_content_type_are_required(served):
    call, _, _ = served
    assert call("/api/review", token=None)[0] == 403
    assert call("/api/review", token="wrong")[0] == 403
    assert call("/api/review", host="evil.example:80")[0] == 403
    assert call("/api/coverage", {}, kind="text/plain")[0] == 415
    assert call("/api/nope")[0] == 404
    assert call("/api/review?t=" + call.token, token=None)[0] == 403  # the API wants the header
    assert call("/api/review", name="")[1]["error"] == "no project selected"
    assert call("/api/review", name="other")[0] == 400


def test_page_session(served):
    call = served[0]

    def get(path, cookie=""):
        con = http.client.HTTPConnection("127.0.0.1", call.port)
        con.request("GET", path, headers={"Cookie": cookie} if cookie else {})
        r = con.getresponse()
        return r, r.read()

    assert get("/")[0].status == 403
    r, _ = get(f"/?t={call.token}")
    cookie = r.getheader("Set-Cookie")
    assert r.status == 303 and r.getheader("Location") == "/"
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    r, page = get("/", cookie.split(";")[0])  # a reload keeps working
    assert r.status == 200 and b"shadowmap" in page and b"{nonce}" not in page and b"{token}" not in page
    assert get("/", f"shadowmap-{call.port}=wrong")[0].status == 403
    assert get("/api/review", cookie.split(";")[0])[0].status == 403  # the API wants the header


def test_status_generate_and_coverage(served):
    call, _, _ = served
    status, data = call("/api/status")
    assert status == 200, data
    assert data["workspace"]["generated"] and not data["workspace"]["stale"]
    assert data["mapping"]["queries"] == 3 and "orders" in data["fake_tables"]
    assert data["mapping"]["databases"] == {"postgres": 5}
    status, data = call("/api/generate", {"table": "products", "depth": 0})
    assert status == 200, data
    assert list(data["tables"]) == ["shop.products"]
    assert call("/api/generate", {"depth": 99})[0] == 400
    status, data = call("/api/coverage", {})
    assert status == 200 and data["total"] == 3 and data["translated"] == 3


def test_review_and_apply(served, project):  # noqa: F811
    call, ws, _ = served
    query = ws / "sql" / "monthly_revenue.sql"
    query.write_text(query.read_text().replace("<> 'cancelled'", "= 'shipped'"))
    (ws / "sql" / "broken.sql").write_text("SELECT nope FROM shop.orders")
    items = {i["name"]: i for i in call("/api/review")[1] if i["status"] != "unchanged"}
    assert items["monthly_revenue.sql"]["applicable"] and not items["broken.sql"]["applicable"]
    assert items["monthly_revenue.sql"]["dialect"] == "postgres"
    assert "statut_commande = 'EXPEDIEE'" in items["monthly_revenue.sql"]["diff"]
    assert "shipped" in items["monthly_revenue.sql"]["fake_sql"]
    # one file that cannot be applied stops the whole batch before anything is written
    assert call("/api/apply", {"names": ["monthly_revenue.sql", "broken.sql"]})[0] == 400
    real = project / "private" / "sql" / "monthly_revenue.sql"
    assert "EXPEDIEE" not in real.read_text()
    status, data = call("/api/apply", {"names": ["monthly_revenue.sql"]})
    assert status == 200, data
    assert "EXPEDIEE" in real.read_text()
    assert call("/api/apply", {"names": ["monthly_revenue.sql"]})[0] == 400


def test_rename_keeps_comments_rejects_invalid_and_conflicts(served):
    call, _, config = served
    data = call("/api/mapping")[1]
    table = next(r for r in data["rows"] if r["kind"] == "table")
    assert table["schema"] == "boutique_prod" and table["database"] == "postgres"
    assert next(r for r in data["rows"] if r["kind"] == "env")["database"] == ""
    before = config.read_text()
    status, err = call(
        "/api/mapping", {"version": data["version"], "changes": [{"path": table["path"], "fake": "Bad Name"}]}
    )
    assert status == 400 and "fake name" in err["error"]
    assert config.read_text() == before
    assert (
        call("/api/mapping", {"version": "old", "changes": [{"path": table["path"], "fake": "t_x"}]})[0]
        == 409
    )
    bad_path = {"version": data["version"], "changes": [{"path": ["schemas", 9], "fake": "t"}]}
    assert call("/api/mapping", bad_path)[0] == 400
    status, out = call(
        "/api/mapping",
        {"version": data["version"], "changes": [{"path": table["path"], "fake": "renamed_t"}]},
    )
    assert status == 200, out
    after = config.read_text()
    assert "renamed_t" in after
    comments = [line for line in before.splitlines() if line.lstrip().startswith("#")]
    assert comments and comments == [line for line in after.splitlines() if line.lstrip().startswith("#")]
    assert call("/api/status")[1]["workspace"]["stale"]


def test_settings_queries_and_schema_dialects(served):
    call, _, config = served
    data = call("/api/settings")[1]
    assert data["values"]["mask_numbers"] is True and "oracle" in data["dialects"]
    assert data["values"]["queries"] == [{"path": "sql/*.sql", "dialect": ""}]
    values = {
        "mask_numbers": False,
        "agent.hosts": ["api.example.com"],
        "agent.env": {"MODE": "x"},
        "queries": [{"path": "sql/*.sql", "dialect": ""}, {"path": "sql/top_*.sql", "dialect": ""}],
        "schemas": {"1": "oracle"},
    }
    status, out = call("/api/settings", {"version": data["version"], "values": values})
    assert status == 200, out
    text = config.read_text()
    assert "mask_numbers: false" in text and "api.example.com" in text and "dialect: oracle" in text
    data = call("/api/settings")[1]
    assert data["values"]["agent.hosts"] == ["api.example.com"]
    assert data["schemas"][1]["dialect"] == "oracle" and data["schemas"][0]["dialect"] == ""
    assert call("/api/status")[1]["mapping"]["databases"] == {"postgres": 4, "oracle": 1}
    bad = [
        {"seed": 3},
        {"agent.hosts": [""]},
        {"real_dialect": "nope"},
        {"schemas": {"9": "oracle"}},
        {"schemas": {"0": "klingon"}},
        {"queries": [{"path": "sql/*.sql", "dialect": "nope"}]},
    ]
    for values in bad:
        assert call("/api/settings", {"version": data["version"], "values": values})[0] == 400, values
    status, _ = call(
        "/api/settings", {"version": data["version"], "values": {"agent.hosts": [], "agent.env": {}}}
    )
    assert status == 200 and "agent:" not in config.read_text()


def test_import_a_database_of_another_dialect(served, tmp_path):
    call, _, config = served
    ddl = tmp_path / "paie.sql"
    ddl.write_text(ORACLE_DDL)
    version = call("/api/mapping")[1]["version"]
    status, out = call("/api/databases/import", {"ddl": str(ddl), "dialect": "oracle", "version": version})
    assert status == 200 and out["tables"] == 1, out
    text = config.read_text()
    assert "real: paie" in text and "dialect: oracle" in text
    status = call("/api/status")[1]
    assert status["mapping"]["databases"] == {"postgres": 5, "oracle": 1}
    # the same database twice is refused
    version = call("/api/mapping")[1]["version"]
    again = call("/api/databases/import", {"ddl": str(ddl), "dialect": "oracle", "version": version})
    assert again[0] == 400 and "already" in again[1]["error"]
    assert call("/api/generate", {"depth": 1})[0] == 200


def test_projects_create_add_switch_and_remove(served, tmp_path):
    call, _, _ = served
    assert [p["name"] for p in call("/api/projects", name="")[1]] == ["demo"]
    oracle = tmp_path / "paie.sql"
    oracle.write_text(ORACLE_DDL)
    body = {
        "name": "rh",
        "directory": str(tmp_path / "rh"),
        "databases": [
            {"ddl": str(FIXTURES / "pg_dump.sql"), "dialect": "postgres"},
            {"ddl": str(oracle), "dialect": "oracle"},
        ],
    }
    status, out = call("/api/projects/create", body, name="")
    assert status == 200, out
    assert (tmp_path / "rh" / "shadowmap.yaml").stat().st_mode & 0o777 == 0o600
    assert call("/api/projects/create", body, name="")[0] == 400  # exists already
    status, data = call("/api/status", name="rh")
    assert status == 200, data
    assert data["mapping"]["databases"]["oracle"] == 1 and not data["workspace"]["generated"]
    assert call("/api/generate", {"depth": 1}, name="rh")[0] == 200
    assert call("/api/status", name="rh")[1]["workspace"]["generated"]
    # the same mapping cannot be registered twice; forgetting keeps the files
    add = {"name": "rh again", "config": str(tmp_path / "rh" / "shadowmap.yaml")}
    assert call("/api/projects/add", add, name="")[0] == 400
    assert call("/api/projects/remove", {"name": "rh"}, name="")[0] == 200
    assert (tmp_path / "rh" / "shadowmap.yaml").is_file()
    status, out = call("/api/projects/add", add, name="")
    assert status == 200 and out["workspace"].endswith("rh/workspace"), out
    bad = {"name": "x", "directory": str(tmp_path / "x"), "databases": []}
    assert call("/api/projects/create", bad, name="")[0] == 400


def test_browse(served, tmp_path):
    call, _, _ = served
    root = tmp_path / "browse"
    (root / "d").mkdir(parents=True)
    (root / "a.sql").write_text("")
    (root / "b.txt").write_text("")
    (root / ".hidden").write_text("")
    status, data = call(f"/api/fs?path={quote(str(root))}&show=sql", name="")
    assert status == 200
    assert [e["name"] for e in data["entries"]] == ["d", "a.sql"]
    assert call("/api/fs?path=/nonexistent/x", name="")[0] == 400


def test_agent_session_is_refused(served, monkeypatch):
    call, _, _ = served
    monkeypatch.setenv("SHADOWMAP_AGENT_MARKERS", "FAKE_AGENT")
    monkeypatch.setenv("FAKE_AGENT", "1")
    status, data = call("/api/status")
    assert status == 400 and "agent session" in data["error"]


def test_name_warnings():
    assert name_warnings("tbl_clients", "clients_x")
    assert name_warnings("orders", "orders")
    assert not name_warnings("tbl_clients", "customers")
    assert not name_warnings("date_inscription", "signup_date")


def test_steps_and_agent_start(served, monkeypatch):
    call, _, _ = served
    steps = {s["name"]: s for s in call("/api/status")[1]["steps"]}
    assert steps["Workspace"]["state"] == "done" and steps["Agent"]["state"] == "todo"
    assert call("/api/agent/start", {})[1]["error"] == "set the agent command in Settings first"
    version = call("/api/settings")[1]["version"]
    values = {"agent.command": ["my-agent", "--flag"], "agent.hosts": ["api.example.com"]}
    assert call("/api/settings", {"version": version, "values": values})[0] == 200
    assert call("/api/settings")[1]["values"]["agent.command"] == ["my-agent", "--flag"]
    started = []
    fake = SimpleNamespace(Popen=lambda cmd, **kw: started.append((cmd, kw)), DEVNULL=-3)
    monkeypatch.setattr("shadowmap.gui.subprocess", fake)  # only the page's own launches
    monkeypatch.setattr("shadowmap.doctor.find_terminal", lambda: ["/usr/bin/xterm", "-e"])
    status, out = call("/api/agent/start", {})
    assert status == 200, out
    cmd, kw = started[0]
    assert cmd[:4] == ["/usr/bin/xterm", "-e", "bash", "-c"] and kw["start_new_session"]
    assert " -m shadowmap agent -c " in cmd[4] and "Press Enter" in cmd[4]
    steps = {s["name"]: s for s in call("/api/status")[1]["steps"]}
    assert steps["Agent"]["state"] == "done"


def test_doctor_endpoint(served):
    call, _, _ = served
    status, checks = call("/api/doctor", name="")
    assert status == 200 and {c["name"] for c in checks} >= {"Python", "Sandbox (bubblewrap)", "socat"}


def test_review_before_generate(served):
    call, ws, _ = served
    shutil.rmtree(ws)
    status, data = call("/api/review")
    assert status == 412 and data["not_generated"]


def test_mongodb_project_from_the_page(served, tmp_path):
    call, _, _ = served
    samples = tmp_path / "samples.json"
    samples.write_text(json.dumps({"tickets": [{"_id": 1, "state": "open", "cost": 2.5, "tags": ["a"]}]}))
    queries = tmp_path / "queries"
    queries.mkdir()
    (queries / "open.json").write_text(json.dumps({"collection": "tickets", "find": {"cost": {"$gt": 1}}}))
    body = {"name": "support", "directory": str(tmp_path / "support"),
            "databases": [{"ddl": str(samples), "dialect": "mongodb", "default_schema": "crm"}],
            "queries": [{"path": str(queries / "*.json"), "dialect": ""}]}  # fmt: skip
    status, out = call("/api/projects/create", body, name="")
    assert status == 200, out
    status, data = call("/api/status", name="support")
    assert data["mapping"]["databases"] == {"mongodb": 1}, data
    status, out = call("/api/generate", {"depth": 1}, name="support")
    assert status == 200, out
    ws = tmp_path / "support" / "workspace"
    fake = next((ws / "sql").glob("*.json"))
    assert "tickets" not in fake.read_text() and list((ws / "mongo").rglob("*.jsonl"))
    fake.write_text(fake.read_text().replace('"$gt"', '"$gte"'))
    status, items = call("/api/review", name="support")
    assert status == 200, items
    (item,) = [i for i in items if i["status"] == "modified"]
    assert item["applicable"] and item["dialect"] == "mongodb", item
    assert {"name": "execution", "status": "pass", "detail": ""} in item["checks"]
    assert '"$gte"' in item["diff"] and '"cost"' in item["real_sql"]
    assert call("/api/apply", {"names": [item["name"]]}, name="support")[0] == 200
    assert '"$gte"' in (queries / "open.json").read_text()
    rows = call("/api/mapping", name="support")[1]["rows"]
    assert any(r["database"] == "mongodb" and "." not in r["fake"] for r in rows)


def test_names_csv_from_the_page(served):
    call, _, _ = served
    status, data = call("/api/mapping/csv")
    assert status == 200 and data["csv"].startswith("kind,scope,real,fake\n")
    version = call("/api/mapping")[1]["version"]
    edited = data["csv"].replace(
        "table,boutique_prod,tbl_clients,customers", "table,boutique_prod,tbl_clients,buyers"
    )
    assert edited != data["csv"]
    assert call("/api/mapping/csv", {"csv": edited, "version": version}) == (200, {"saved": 1})
    stale = edited.replace("tbl_clients,buyers", "tbl_clients,patrons")
    assert call("/api/mapping/csv", {"csv": stale, "version": version})[0] == 409
    assert call("/api/mapping/csv", {"csv": "a,b\n", "version": call("/api/mapping")[1]["version"]})[0] == 400


def test_projects_choose_and_change_paths(served, tmp_path):
    call, _, _ = served
    body = {
        "name": "rh",
        "directory": str(tmp_path / "private" / "rh"),
        "workspace": str(tmp_path / "fake" / "rh"),
        "databases": [{"ddl": str(FIXTURES / "pg_dump.sql"), "dialect": "postgres"}],
    }
    status, out = call("/api/projects/create", body, name="")
    assert status == 200 and out["project"]["workspace"] == str(tmp_path / "fake" / "rh"), out
    assert call("/api/generate", {"depth": 1}, name="rh")[0] == 200
    assert (tmp_path / "fake" / "rh" / "manifest.json").is_file()
    # another project cannot share or nest in that workspace
    other = {**body, "name": "paie", "directory": str(tmp_path / "private" / "paie")}
    for ws in (tmp_path / "fake" / "rh", tmp_path / "fake" / "rh" / "sub", tmp_path / "fake"):
        status, out = call("/api/projects/create", {**other, "workspace": str(ws)}, name="")
        assert status == 400 and "overlaps" in out["error"], out
    # rename and move the workspace: only paths change
    change = {"name": "rh", "new_name": "hr", "workspace": str(tmp_path / "fake2")}
    status, out = call("/api/projects/update", change, name="")
    assert status == 200 and out["name"] == "hr" and out["workspace"] == str(tmp_path / "fake2"), out
    assert not out["generated"] and (tmp_path / "fake" / "rh" / "manifest.json").is_file()
    assert call("/api/status", name="hr")[0] == 200
    bad = {"name": "hr", "workspace": str(tmp_path / "private" / "rh")}
    assert call("/api/projects/update", bad, name="")[0] == 400
    assert call("/api/projects/update", {"name": "nope"}, name="")[0] == 400


def test_private_files_never_inside_another_workspace(served, tmp_path):
    call, _, _ = served
    tmp_path = tmp_path / "own"
    ddl = [{"ddl": str(FIXTURES / "pg_dump.sql"), "dialect": "postgres"}]
    base = {"databases": ddl}
    a = {**base, "name": "a", "directory": str(tmp_path / "a"), "workspace": str(tmp_path / "ws")}
    status, out = call("/api/projects/create", a, name="")
    assert status == 200, out
    # b's private folder inside a's workspace: a's agent would read it, regenerating a would delete it
    b = {**base, "name": "b", "directory": str(tmp_path / "ws" / "b"), "workspace": str(tmp_path / "wsb")}
    status, out = call("/api/projects/create", b, name="")
    assert status == 400 and "inside the workspace" in out["error"], out
    assert not (tmp_path / "ws" / "b" / "shadowmap.yaml").exists()
    # c's workspace holding a's private folder
    c = {**base, "name": "c", "directory": str(tmp_path / "c"), "workspace": str(tmp_path / "a")}
    status, out = call("/api/projects/create", c, name="")
    assert status == 400 and "contains the private folder" in out["error"], out
    a_moved = {"name": "a", "workspace": str(tmp_path / "c2")}
    assert call("/api/projects/update", a_moved, name="")[0] == 200
    up = {"name": "a", "workspace": str(tmp_path / "a" / "..")}
    status, out = call("/api/projects/update", up, name="")
    assert status == 400, out
