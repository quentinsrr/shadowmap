import io
import json
import os
import shutil

import pytest
from conftest import EXAMPLE
from typer.testing import CliRunner

from shadowmap.cli import Context, app
from shadowmap.mcp_server import McpServer

runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch):
    private = tmp_path / "private"
    shutil.copytree(EXAMPLE, private, ignore=shutil.ignore_patterns(".shadowmap", "workspace"))
    monkeypatch.chdir(private)
    return tmp_path


def run(*args, code=0, **kwargs):
    result = runner.invoke(app, [str(a) for a in args], **kwargs)
    assert result.exit_code == code, result.output
    return result.output


def test_end_to_end(project):
    ws = project / "ws"
    assert "leak scan passed" in run("generate", "-o", ws)
    run("validate", "-w", ws)
    query = ws / "sql" / "monthly_revenue.sql"
    run("validate", "-w", ws, query)
    assert run("reverse", query, "--against", "sql/monthly_revenue.sql") == ""
    query.write_text(query.read_text().replace("<> 'cancelled'", "= 'shipped'"))
    diff = run("reverse", query, "--against", "sql/monthly_revenue.sql")
    assert "+    c.statut_commande = 'EXPEDIEE'" in diff
    out = run("replay", query, "-w", ws, "--contract", "monthly_revenue")
    assert "dry-run" in out and "boutique_prod.tbl_commandes" in out
    assert "already exists" in run("generate", "-o", ws, code=2)
    run("generate", "-o", ws, "--force")


def test_review_and_apply(project):
    ws = project / "ws"
    run("generate", "-o", ws)
    assert "0 changed" in run("review", "-w", ws)
    query = ws / "sql" / "monthly_revenue.sql"
    query.write_text(query.read_text().replace("<> 'cancelled'", "= 'shipped'"))
    (ws / "sql" / "orders_per_state.sql").write_text(
        "SELECT state, COUNT(*) AS n FROM shop.orders GROUP BY state"
    )
    (ws / "sql" / "broken.sql").write_text("SELECT nope FROM shop.orders")
    (ws / "sql" / "top_customers.sql").unlink()
    out = run("review", "-w", ws, code=1)  # one file fails its checks
    assert "4 changed" in out and "== DELETED  top_customers.sql" in out
    assert "+    c.statut_commande = 'EXPEDIEE'" in out and "FAIL" in out
    run("review", "-w", ws, "--apply", "--yes", code=1)
    real = project / "private" / "sql"
    assert "statut_commande = 'EXPEDIEE'" in (real / "monthly_revenue.sql").read_text()
    assert "boutique_prod.tbl_commandes" in (real / "orders_per_state.sql").read_text()
    assert not (real / "broken.sql").exists() and (real / "top_customers.sql").exists()
    (ws / "sql" / "broken.sql").unlink()
    out = run("review", "-w", ws)  # applied files now match the baseline
    assert "== MODIFIED" not in out and "== NEW" not in out


def test_sliced_workspace(project):
    ws = project / "ws"
    run("generate", "-o", ws, "--table", "products", "--depth", "0")
    assert "customers" not in (ws / "schema.sql").read_text()
    assert list((ws / "sql").iterdir()) == []
    run("validate", "-w", ws)
    write = ws / "sql" / "w.sql"
    write.write_text("UPDATE shop.products SET unit_cost = 5")
    run("validate", "-w", ws, write)
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "describe_schema"}}
    out = run("serve-mcp", "-w", ws, input=json.dumps(ask) + "\n")
    assert "products" in out and "orders" not in out


def test_rewrite_and_slice(project):
    out = run("rewrite", "-", input="SELECT courriel FROM boutique_prod.tbl_clients")
    assert "shop.customers" in out
    data = json.loads(run("slice", "--table", "orders", "--depth", "1"))
    assert "shop.orders" in [t["table"] for t in data["tables"]]
    assert run("slice", "--table", "orders", "--format", "mermaid").startswith("graph LR")
    run("slice", code=2)


def test_validation_failure_and_tampering(project):
    ws = project / "ws"
    run("generate", "-o", ws)
    bad = ws / "sql" / "bad.sql"
    bad.write_text("SELECT nope FROM shop.orders")
    run("validate", "-w", ws, bad, code=1)
    bad.write_text("-- tbl_clients")
    assert "leak guard" in run("validate", "-w", ws, code=2)


def test_env_wrap_isolates_the_child(project, monkeypatch):
    ws = project / "ws"
    run("generate", "-o", ws)
    monkeypatch.setenv("BOUTIQUE_STRIPE_KEY", "a-real-value")
    monkeypatch.setenv("UNRELATED_TOKEN", "x")
    check = (
        "import os, sys; sys.exit(0 if os.environ['DATABASE_URL'] == 'shadow.duckdb' "
        "and not {'BOUTIQUE_STRIPE_KEY', 'UNRELATED_TOKEN'} & set(os.environ) else 3)"
    )
    run("env-wrap", "-w", ws, "--", "python3", "-c", check)
    run("env-wrap", "-w", ws, "--", "sh", "-c", "exit 7", code=7)


def test_init_from_ddl(project):
    ddl = EXAMPLE.parent.parent / "tests" / "fixtures" / "pg_dump.sql"
    run("init", "rh.yaml", "--from-ddl", ddl)
    ws = project / "rh"
    run("generate", "-c", "rh.yaml", "-o", ws)
    run("validate", "-c", "rh.yaml", "-w", ws)
    fake = "SELECT t02.c02, COUNT(*) AS n FROM s1.t02 JOIN s1.t03 ON t03.c01 = t02.c01 GROUP BY 1"
    (ws / "q.sql").write_text(fake)
    assert "rh.absences" in run("reverse", ws / "q.sql", "-c", "rh.yaml")


def test_real_side_commands_refuse_to_run_under_an_agent(project, monkeypatch):
    ws = project / "ws"
    run("generate", "-o", ws)
    monkeypatch.setenv("SOME_AGENT_SESSION", "1")
    monkeypatch.setenv("SHADOWMAP_AGENT_MARKERS", "SOME_AGENT_SESSION")
    for args in (
        ["rewrite", "sql/top_customers.sql"],
        ["reverse", ws / "sql" / "monthly_revenue.sql"],
        ["generate", "-o", project / "other"],
        ["init", "x.yaml"],
        ["slice", "--table", "orders"],
        ["agent", "-w", ws, "--", "true"],
        ["review", "-w", ws],
    ):
        assert "agent session is detected" in run(*args, code=2)
    out = run("validate", "-w", ws)  # agent-safe: fake names only, and no warning naming real things
    assert "warning" not in out


def test_markers_from_the_config(project, monkeypatch):
    config = project / "private" / "shadowmap.yaml"
    config.write_text(config.read_text() + "\nagent: {markers: [OTHER_AGENT]}\n")
    monkeypatch.setenv("OTHER_AGENT", "1")
    assert "agent session is detected (OTHER_AGENT)" in run("rewrite", "sql/top_customers.sql", code=2)


def test_init(project):
    run("init", "new/shadowmap.yaml")
    run("generate", "-c", "new/shadowmap.yaml", "-o", project / "ws2")
    run("init", "new/shadowmap.yaml", code=2)


def test_mcp(project):
    ws = project / "ws"
    run("generate", "-o", ws)
    ctx = Context.load(project / "private" / "shadowmap.yaml")
    server = McpServer(ctx.config, ws / "shadow.duckdb", ctx.rewriter, ctx.lineage(), ctx.guard())

    def tool(ident, name, **arguments):
        return {
            "jsonrpc": "2.0",
            "id": ident,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        tool(3, "describe_schema"),
        tool(4, "run_query", sql="SELECT count(*) AS n FROM shop.orders"),
        tool(5, "validate_query", sql="SELECT id FROM shop.orders"),
        tool(6, "slice", ref="orders"),
        tool(7, "run_query", sql="DELETE FROM shop.orders"),
        tool(8, "run_query", sql="SELECT 'tbl_clients' AS v FROM shop.orders"),
        tool(9, "nope"),
        {"jsonrpc": "2.0", "id": 10, "method": "nope"},
    ]
    out = io.StringIO()
    server.serve(io.StringIO("".join(json.dumps(m) + "\n" for m in messages) + "{bad\n"), out)
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    by_id = {a["id"]: a for a in answers}
    assert len(answers) == len(messages)  # one notification without answer, one parse error
    assert len(by_id[2]["result"]["tools"]) == 5
    assert json.loads(by_id[4]["result"]["content"][0]["text"])["rows"] == [[600]]
    assert [by_id[i]["result"]["isError"] for i in range(3, 9)] == [False] * 4 + [True] * 2
    assert by_id[8]["result"]["content"][0]["text"] == "answer blocked by the leak guard"
    assert (by_id[9]["error"]["code"], by_id[10]["error"]["code"], by_id[None]["error"]["code"]) == (
        -32602,
        -32601,
        -32700,
    )
    assert "tbl_" not in out.getvalue()


def test_coverage_counts_without_names(project):
    (project / "private" / "sql" / "odd.sql").write_text(
        "SELECT secret_fn(courriel) FROM boutique_prod.tbl_clients"
    )
    result = runner.invoke(app, ["coverage"])
    assert result.exit_code == 1
    assert "3/4 file(s) translated" in result.stdout and "UnknownIdentifierError (function)" in result.stdout
    assert "secret_fn" not in result.stdout and "odd" not in result.stdout
    result = runner.invoke(app, ["coverage", "--details"])
    assert "secret_fn" in result.output


def test_several_dialects_in_one_project(project):
    private = project / "private"
    config = private / "shadowmap.yaml"
    text = config.read_text()
    text = text.replace(
        'queries: ["sql/*.sql"]', 'queries: ["sql/*.sql", {path: "oracle/*.sql", dialect: oracle}]'
    )
    text = text.replace("  - real: pilotage\n", "  - real: pilotage\n    dialect: oracle\n")
    config.write_text(text)
    (private / "oracle").mkdir()
    (private / "oracle" / "first_clients.sql").write_text(
        "SELECT NVL(courriel, 'none') AS contact FROM boutique_prod.tbl_clients WHERE ROWNUM <= 5"
    )
    ws = project / "ws"
    run("generate", "-o", ws)
    assert "4/4" in run("coverage")
    fake = next(p for p in (ws / "sql").iterdir() if "LIMIT 5" in p.read_text())
    fake.write_text(fake.read_text().replace("LIMIT 5", "LIMIT 7"))
    # a new file that only reads the Oracle schema goes back in Oracle
    (ws / "sql" / "periods.sql").write_text(
        "SELECT period, CURRENT_TIMESTAMP AS at FROM reporting.monthly_sales"
    )
    out = run("review", "-w", ws)
    assert "FETCH FIRST 7 ROWS ONLY" in out and "LIMIT 7" not in out
    assert "SYSTIMESTAMP" in out and "FROM pilotage.ca_mensuel" in out
    # a file mixing both databases cannot run anywhere
    (ws / "sql" / "mixed.sql").write_text(
        "SELECT c.email FROM shop.customers AS c JOIN reporting.monthly_sales AS r ON r.tier = c.tier"
    )
    assert "different dialects" in run("review", "-w", ws, code=1)


def test_projects_and_import_ddl(project, tmp_path):
    ddl = tmp_path / "paie.sql"
    ddl.write_text("CREATE TABLE PAIE.BULLETINS (ID_BULLETIN NUMBER(10) PRIMARY KEY, NET NUMBER(12,2));")
    assert "added 1 table(s)" in run("import-ddl", ddl, "--dialect", "oracle")
    assert "already in the mapping" in run("import-ddl", ddl, "--dialect", "oracle", code=2)
    assert "no project yet" in run("projects")
    run("projects", "add", "shop")
    assert "shop" in run("projects")
    run("projects", "add", "shop", code=2)
    run("projects", "remove", "shop")
    assert "no project yet" in run("projects")


def test_doctor_and_default_agent_command(project, monkeypatch):
    from shadowmap import doctor

    monkeypatch.setattr(doctor, "_sandbox_works", lambda: (False, "blocked"))
    monkeypatch.setattr(doctor.shutil, "which", lambda name: "/usr/bin/" + name)
    out = run("doctor", code=1)
    assert "FAIL  Sandbox (bubblewrap): blocked" in out and "apparmor_restrict_unprivileged_userns" in out
    ws = project / "ws"
    run("generate", "-o", ws)
    assert "no agent command" in run("agent", "-w", ws, code=2)


def test_terminal_command(monkeypatch):
    from shadowmap import doctor

    monkeypatch.setenv("TERMINAL", "kitty")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: f"/usr/bin/{name}")
    cmd = doctor.in_terminal(["shadowmap", "agent", "-w", "my ws"])
    assert cmd[:3] == ["/usr/bin/kitty", "bash", "-c"] and "'my ws'" in cmd[3]
    monkeypatch.delenv("TERMINAL")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None)
    with pytest.raises(OSError):
        doctor.in_terminal(["x"])


def test_names_csv_round_trip(project, tmp_path):
    import csv

    out = tmp_path / "names.csv"
    run("export-names", out)
    assert out.stat().st_mode & 0o777 == 0o600
    rows = list(csv.reader(out.open()))
    assert rows[0] == ["kind", "scope", "real", "fake"]
    assert run("import-names", out).startswith("0 fake name(s)")
    table = next(r for r in rows if r[0] == "table" and r[2] == "tbl_clients")
    table[3] = "buyers"
    csv.writer(out.open("w")).writerows(rows)
    assert run("import-names", out).startswith("1 fake name(s)")
    assert "fake: buyers" in (project / "private" / "shadowmap.yaml").read_text()
    table[3] = "Bad Name"
    csv.writer(out.open("w")).writerows(rows)
    run("import-names", out, code=2)
    out.write_text("kind,scope,real,fake\ntable,boutique_prod,nope,x\n")
    assert "no table" in run("import-names", out, code=2)


def test_scan_files_before_sharing(project, tmp_path):
    clean, leaky = tmp_path / "clean.md", tmp_path / "share"
    clean.write_text("SELECT tier FROM shop.customers\n")
    leaky.mkdir()
    (leaky / "notes.ipynb").write_text('{"cells": ["SELECT * FROM boutique_prod.tbl_clients"]}')
    assert "nothing found" in run("scan", clean)
    out = run("scan", clean, leaky, code=1)
    assert "real-name" in out and "notes.ipynb" in out and "tbl_clients" not in out.split("real-name")[1]


def test_a_folder_given_as_a_query_file_says_so(tmp_path):
    result = CliRunner().invoke(app, ["rewrite", str(tmp_path), "-c", str(EXAMPLE / "shadowmap.yaml")])
    assert result.exit_code == 2
    assert "is a folder" in result.output


def test_review_names_query_files_left_outside_sql(tmp_path):
    from shadowmap.review import stray_queries

    (tmp_path / "sql").mkdir()
    (tmp_path / "sql" / "a.sql").write_text("SELECT 1")
    (tmp_path / "schema.sql").write_text("")
    (tmp_path / "draft.sql").write_text("SELECT 1")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "b.sql").write_text("SELECT 1")
    assert stray_queries(tmp_path) == ["draft.sql", "notes/b.sql"]


def test_review_warns_when_the_mapping_is_newer(project):
    ws = project / "ws"
    run("generate", "-o", ws)
    assert "regenerate" not in run("review", "-w", ws)
    later = (ws / "manifest.json").stat().st_mtime + 10
    os.utime("shadowmap.yaml", (later, later))
    assert "mapping changed after the workspace was generated" in run("review", "-w", ws)


def test_scan_gives_line_numbers_not_text(project):
    notes = project / "notes.md"
    notes.write_text("intro\nla table tbl_clients\nfin\n")
    out = run("scan", notes, code=1)
    assert "line 2" in out and "tbl_clients" not in out.replace(str(notes), "")


def test_slice_suggests_a_close_name_of_the_same_side_only(project):
    assert "did you mean 'shop.customers'" in run("slice", "--table", "shop.customer", code=2)
    # A real name given as a fake one gets no hint: the answer would confirm it.
    assert "did you mean" not in run("slice", "--table", "boutique_prod.tbl_clients", code=2)


def test_a_missing_file_is_said_in_plain_words(project):
    assert "nope.csv: no such file" in run("import-names", "nope.csv", code=2)
