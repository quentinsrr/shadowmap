import http.client
import json
import threading

import pytest
from test_cli import project, run  # noqa: F401 - project is a fixture

from shadowmap.cli import Context, _review_items
from shadowmap.gui import Gui, name_warnings


@pytest.fixture
def served(project):  # noqa: F811
    ws = project / "ws"
    run("generate", "-o", ws)
    config = project / "private" / "shadowmap.yaml"
    gui = Gui(config, ws, config.parent, lambda: _review_items(Context.load(config), ws, quiet=True))
    server = gui.server()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def call(path, body=None, token=gui.token, host=f"127.0.0.1:{port}"):
        con = http.client.HTTPConnection("127.0.0.1", port)
        headers = {"Host": host}
        if token:
            headers["X-Shadowmap-Token"] = token
        if body is not None:
            headers["Content-Type"] = "application/json"
        con.request(
            "POST" if body is not None else "GET",
            path,
            json.dumps(body) if body is not None else None,
            headers,
        )
        r = con.getresponse()
        data = r.read()
        return r.status, data

    yield call, ws, config
    server.shutdown()
    server.server_close()


def test_token_and_host_are_required(served):
    call, _, _ = served
    assert call("/api/review", token=None)[0] == 403
    assert call("/api/review", token="wrong")[0] == 403
    assert call("/api/review", host="evil.example:80")[0] == 403
    status, page = call("/")
    assert status == 200 and b"shadowmap" in page


def test_review_and_apply(served, project):  # noqa: F811
    call, ws, _ = served
    query = ws / "sql" / "monthly_revenue.sql"
    query.write_text(query.read_text().replace("<> 'cancelled'", "= 'shipped'"))
    items = json.loads(call("/api/review")[1])
    assert [i["name"] for i in items] == ["monthly_revenue.sql"] and items[0]["applicable"]
    assert "statut_commande = 'EXPEDIEE'" in items[0]["diff"]
    status, data = call("/api/apply", {"name": "monthly_revenue.sql"})
    assert status == 200, data
    assert "EXPEDIEE" in (project / "private" / "sql" / "monthly_revenue.sql").read_text()
    assert json.loads(call("/api/review")[1]) == []
    assert call("/api/apply", {"name": "monthly_revenue.sql"})[0] == 400


def test_rename_keeps_comments_and_rejects_invalid(served):
    call, _, config = served
    rows = json.loads(call("/api/mapping")[1])
    table = next(r for r in rows if r["kind"] == "table")
    before = config.read_text()
    assert call("/api/mapping", {"changes": [{"path": table["path"], "fake": "Bad Name"}]})[0] == 400
    assert config.read_text() == before
    status, data = call("/api/mapping", {"changes": [{"path": table["path"], "fake": "renamed_t"}]})
    assert status == 200, data
    after = config.read_text()
    assert "renamed_t" in after
    assert [line for line in before.splitlines() if line.lstrip().startswith("#")] == [
        line for line in after.splitlines() if line.lstrip().startswith("#")
    ]


def test_name_warnings():
    assert name_warnings("tbl_clients", "clients_x")
    assert name_warnings("orders", "orders")
    assert not name_warnings("tbl_clients", "customers")
