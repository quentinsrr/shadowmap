import http.client
import json
import threading

import pytest
from test_cli import project, run  # noqa: F401 - project is a fixture

from shadowmap.gui import Gui, name_warnings


@pytest.fixture
def served(project):  # noqa: F811
    ws = project / "ws"
    run("generate", "-o", ws)
    config = project / "private" / "shadowmap.yaml"
    gui = Gui(config, ws)
    server = gui.server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(path, body=None, token=gui.token, host=f"127.0.0.1:{port}", kind="application/json"):
        con = http.client.HTTPConnection("127.0.0.1", port)
        headers = {"Host": host}
        if token:
            headers["X-Shadowmap-Token"] = token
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
    call, _, config = served
    status, data = call("/api/status")
    assert status == 200, data
    assert data["workspace"]["generated"] and not data["workspace"]["stale"]
    assert data["mapping"]["queries"] == 3 and "orders" in data["fake_tables"]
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
    assert (
        call(
            "/api/mapping", {"version": data["version"], "changes": [{"path": ["schemas", 9], "fake": "t"}]}
        )[0]
        == 400
    )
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


def test_settings(served):
    call, _, config = served
    data = call("/api/settings")[1]
    assert data["values"]["mask_numbers"] is True and "postgres" in data["dialects"]
    values = {"mask_numbers": False, "agent.hosts": ["api.example.com"], "agent.env": {"MODE": "x"}}
    status, out = call("/api/settings", {"version": data["version"], "values": values})
    assert status == 200, out
    text = config.read_text()
    assert "mask_numbers: false" in text and "api.example.com" in text
    data = call("/api/settings")[1]
    assert data["values"]["agent.hosts"] == ["api.example.com"]
    bad = [{"seed": 3}, {"agent.hosts": [""]}, {"real_dialect": 5}]
    for values in bad:
        assert call("/api/settings", {"version": data["version"], "values": values})[0] == 400, values
    status, _ = call(
        "/api/settings", {"version": data["version"], "values": {"agent.hosts": [], "agent.env": {}}}
    )
    assert status == 200 and "agent:" not in config.read_text()


def test_name_warnings():
    assert name_warnings("tbl_clients", "clients_x")
    assert name_warnings("orders", "orders")
    assert not name_warnings("tbl_clients", "customers")
