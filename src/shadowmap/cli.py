"""Command line interface. Exit codes: 0 success, 1 failed validation, 2 refused or invalid input."""

from __future__ import annotations

import difflib
import functools
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import replace
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

import duckdb
import typer

from .contracts import Report, check_mongo, check_properties, check_query, check_tables
from .ddl_import import draft_mapping
from .env_guard import LeakGuard, wrapped_env
from .errors import ConfigError, ShadowmapError
from .lineage import Lineage
from .mcp_server import McpServer
from .project import REFUSAL, Context, agent_session, database, guard_warnings, query_sources_dialect
from .proxy import AllowlistProxy
from .replay import DryRunReplayExecutor, prepare
from .review import stray_queries
from .sandbox import run_sandboxed, sandbox_command
from .synth_db import open_sandbox

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_enable=False)

TEMPLATE = """\
# Private file: it links real names to fake ones. Keep it outside the agent workspace.
version: 1
seed: {seed}
real_dialect: postgres
# real_env_file: .env        # only read to check that its values do not leak

env:
  - {{real: PROD_DATABASE_URL, fake: DATABASE_URL, kind: duckdb_path}}

schemas:
  - real: crm_prod
    fake: shop
    tables:
      - real: tbl_clients
        fake: customers
        rows: 50
        columns:
          - {{real: id_client, fake: customer_id, type: INTEGER, primary_key: true}}
          - {{real: courriel, fake: email, type: VARCHAR, synth: {{pattern: "????####@example.com"}}}}

# queries: ["sql/*.sql"]
"""


class Direction(str, Enum):  # noqa: UP042 - typer renders str enums as choices
    upstream = "upstream"
    downstream = "downstream"
    both = "both"


class Format(str, Enum):  # noqa: UP042
    json = "json"
    mermaid = "mermaid"


ConfigOpt = Annotated[Path, typer.Option("--config", "-c", help="Private mapping file")]
WorkspaceOpt = Annotated[Path, typer.Option("--workspace", "-w", help="Agent workspace")]
DialectOpt = Annotated[
    str | None, typer.Option(help="SQL dialect of the real SQL; default: from `queries` or the tables read")
]
DEFAULT_CONFIG = Path("shadowmap.yaml")
DEFAULT_WORKSPACE = Path("workspace")


def command(
    *args: Any, real_side: bool = True, **kwargs: Any
) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Register a command whose expected failures become one clean message.

    `real_side`: the command reads or prints real names. It refuses to run under a coding agent, whose
    tool outputs leave the machine (accident prevention, not a security boundary).
    """

    def wrap(fn: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(fn)
        def run(*a: Any, **k: Any) -> None:
            if real_side and (marker := agent_session()):
                typer.echo(f"error: {REFUSAL.format(marker)}", err=True)
                raise typer.Exit(2)
            try:
                fn(*a, **k)
            except (ShadowmapError, OSError, duckdb.Error) as e:
                typer.echo(f"error: {_describe(e)}", err=True)
                raise typer.Exit(2) from e

        app.command(*args, **kwargs)(run)
        return fn

    return wrap


def _warn(guard: LeakGuard) -> None:
    # Printing names is fine here: these commands run on the real side, in the user's terminal.
    for line in guard_warnings(guard):
        typer.echo(f"warning: {line}", err=True)


def _describe(e: Exception) -> str:
    """An OS error in plain words: `path: no such file`, not `[Errno 2] ...`."""
    if isinstance(e, OSError) and e.filename is not None and e.strerror:
        reason = {FileNotFoundError: "no such file", IsADirectoryError: "is a folder, not a file",
                  PermissionError: "permission denied"}.get(type(e), e.strerror.lower())  # fmt: skip
        return f"{e.filename}: {reason}"
    return str(e)


def _read(source: str) -> str:
    if source == "-":
        return sys.stdin.read()
    path = Path(source)
    if path.is_dir():
        raise ConfigError(
            f"{source} is a folder: give query files (for example {source}/*.sql) or -w for a workspace"
        )
    if not path.is_file():
        raise ConfigError(f"{source}: no such file")
    return path.read_text(encoding="utf-8")


def _write(text: str, out: Path | None) -> None:
    if out is None:
        typer.echo(text, nl=False)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


@command()
def init(
    path: Annotated[Path, typer.Argument(help="File to create")] = DEFAULT_CONFIG,
    from_ddl: Annotated[Path | None, typer.Option("--from-ddl", help="Draft the mapping from DDL")] = None,
    dialect: Annotated[str, typer.Option(help="Dialect of the DDL")] = "postgres",
    default_schema: Annotated[str, typer.Option(help="Schema of unqualified tables")] = "public",
) -> None:
    """Create a starter mapping with a random seed, empty or drafted from DDL."""
    if path.exists():
        raise ConfigError(f"{path} already exists")
    if from_ddl is None:
        _write(TEMPLATE.format(seed=secrets.randbits(63)), path)
        typer.echo(f"created {path}: an example to replace with your tables, or draft one with `--from-ddl`")
        return
    draft = draft_mapping(from_ddl.read_text(encoding="utf-8"), dialect, default_schema)
    _write(draft.to_yaml(), path)
    tables = sum(len(s["tables"]) for s in draft.data["schemas"])
    typer.echo(f"created {path}: {tables} table(s); rename the fake names before `generate`")
    for note in draft.notes:
        typer.echo(f"note: {note}", err=True)


@command()
def generate(
    config: ConfigOpt = DEFAULT_CONFIG,
    out: Annotated[Path, typer.Option("--out", "-o", help="Workspace to create")] = DEFAULT_WORKSPACE,
    table: Annotated[str | None, typer.Option(help="Only expose the slice around this fake table")] = None,
    depth: Annotated[int, typer.Option(min=0, help="Slice depth")] = 1,
    force: Annotated[bool, typer.Option("--force", help="Replace a generated workspace")] = False,
) -> None:
    """Build the agent workspace: mock env, synthetic DuckDB and rewritten queries."""
    ctx = Context.load(config)
    _warn(ctx.guard())
    counts, files = ctx.generate(out, table, depth, force)
    for name, n in counts.items():
        typer.echo(
            f"{name}: {n} rows"
            + (" (empty on purpose: rows: 0, a target your queries fill)" if n == 0 else "")
        )
    typer.echo(f"{files} query file(s), leak scan passed, workspace ready: {out}")
    if not files:
        typer.echo("note: no query for the agent; list your SQL files under `queries`", err=True)


@command()
def rewrite(
    source: Annotated[str, typer.Argument(help="Real SQL file, or - for stdin")],
    config: ConfigOpt = DEFAULT_CONFIG,
    out: Annotated[Path | None, typer.Option("--out", "-o")] = None,
    dialect: DialectOpt = None,
) -> None:
    """Translate real SQL to mock SQL (forward)."""
    ctx = Context.load(config)
    if dialect is None and source != "-":
        dialect = query_sources_dialect(ctx, Path(source))
    text = ctx.rewriter.using(dialect).forward(_read(source))
    guard = ctx.guard()
    _warn(guard)
    guard.enforce(guard.scan_text(text, "rewritten SQL"))
    ctx.rewriter.store.save()
    _write(text, out)


@command()
def coverage(
    sources: Annotated[list[Path] | None, typer.Argument(help="Real SQL files; default: `queries`")] = None,
    config: ConfigOpt = DEFAULT_CONFIG,
    details: Annotated[
        bool, typer.Option("--details", help="Also print each failing file and message (private)")
    ] = False,
) -> None:
    """Try to translate every real query. The default output holds counts only, safe to share."""
    ctx = Context.load(config)
    result = ctx.coverage(sources or None)
    typer.echo(f"{result.total - len(result.failures)}/{result.total} file(s) translated")
    for kind, count in result.kinds:
        typer.echo(f"  {count:>4}  {kind}")
    if details:
        for f in result.failures:
            typer.echo(f"\n{f.path}\n  {f.kind}: {f.message}", err=True)
    elif result.failures:
        typer.echo("(--details names each file and its message: private, real names)", err=True)
    if result.failures:
        raise typer.Exit(1)


@command()
def reverse(
    source: Annotated[str, typer.Argument(help="Mock SQL file, or - for stdin")],
    config: ConfigOpt = DEFAULT_CONFIG,
    out: Annotated[Path | None, typer.Option("--out", "-o")] = None,
    against: Annotated[Path | None, typer.Option(help="Real SQL file: print a unified diff instead")] = None,
    dialect: DialectOpt = None,
) -> None:
    """Translate mock SQL back to real SQL. The output is private."""
    ctx = Context.load(config)
    sql = _read(source)
    if dialect is None:
        dialect = ctx.dialect_for(against, sql)
    rewriter = ctx.rewriter.using(dialect)
    text = rewriter.reverse(sql)
    if against:
        before = rewriter.normalize(against.read_text(encoding="utf-8"))
        lines = difflib.unified_diff(
            before.splitlines(keepends=True), text.splitlines(keepends=True), str(against), "agent"
        )
        text = "".join(lines)
    _write(text, out)


@command("slice")
def slice_(
    table: Annotated[str | None, typer.Option(help="Fake table, optionally schema-qualified")] = None,
    column: Annotated[str | None, typer.Option(help="Fake table.column or schema.table.column")] = None,
    depth: Annotated[int, typer.Option(min=0)] = 1,
    direction: Annotated[Direction, typer.Option()] = Direction.both,
    fmt: Annotated[Format, typer.Option("--format")] = Format.json,
    real: Annotated[bool, typer.Option("--real", help="Use real names (private output)")] = False,
    config: ConfigOpt = DEFAULT_CONFIG,
) -> None:
    """Extract the minimal lineage around a table or a column."""
    ref = table or column
    if not ref or (table and column):
        raise ConfigError("give either --table or --column")
    ctx = Context.load(config)
    graph, side = ctx.lineage(), "real" if real else "fake"
    part = graph.slice(ref, depth, direction.value, side)
    text = (
        graph.to_mermaid(part, side)
        if fmt is Format.mermaid
        else json.dumps(graph.to_dict(part, side), indent=2)
    )
    if not real:
        guard = ctx.guard()
        _warn(guard)
        guard.enforce(guard.scan_text(text, "slice"))
        ctx.rewriter.store.save()
    _write(text.rstrip("\n") + "\n", None)


def _finish(reports: list[Report], as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps([{"ok": r.ok, **r.model_dump()} for r in reports], indent=2))
    else:
        typer.echo("\n".join(r.to_text() for r in reports), nl=False)
    if not all(r.ok for r in reports):
        raise typer.Exit(1)


@command(real_side=False)
def validate(
    sources: Annotated[list[str] | None, typer.Argument(help="Mock SQL files, or - for stdin")] = None,
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    contract: Annotated[
        str | None, typer.Option(help="Contract of the query; defaults to the file name")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Shadow check: scan the workspace, then check the tables, or the given mock queries."""
    ctx = Context.load(config, agent_safe=True)
    guard = ctx.guard()
    guard.enforce(guard.scan_tree(workspace))
    if contract and len(sources or []) != 1:
        raise ConfigError("--contract needs exactly one query")
    reports = []
    scope = ctx.scope(workspace)
    with open_sandbox(database(workspace), scope) as con:
        if not sources:
            reports.append(check_tables(con, scope))
        known = {c.name for c in ctx.config.contracts}
        for source in sources or []:
            name = contract or Path(source).stem
            rule = ctx.config.contract(name) if contract or name in known else None
            if source.endswith((".yml", ".yaml")):
                reports.append(check_properties(ctx.rewriter, _read(source), source))
            elif source.endswith(".json"):
                reports.append(check_mongo(scope, ctx.rewriter, _read(source), source, workspace))
            else:
                reports.append(check_query(con, scope, _read(source), rule, ctx.rewriter, source))
    _finish(reports, as_json)


@command("mongo-run", real_side=False)
def mongo_run(
    source: Annotated[str, typer.Argument(help="MongoDB query file (JSON), or - for stdin")],
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    limit: Annotated[int, typer.Option(help="Documents to print at most")] = 20,
) -> None:
    """Run a MongoDB query file on the mock collections of the workspace; prints JSON lines."""
    from .mongo_eval import run_query

    docs = run_query(workspace, _read(source))
    for doc in docs[:limit]:
        typer.echo(json.dumps(doc, ensure_ascii=False, default=str))
    typer.echo(f"{len(docs)} document(s)" + (f", {limit} shown" if len(docs) > limit else ""), err=True)


@command()
def replay(
    source: Annotated[str, typer.Argument(help="Mock SQL file, or - for stdin")],
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    contract: Annotated[str | None, typer.Option()] = None,
    allow_writes: Annotated[bool, typer.Option("--allow-writes")] = False,
) -> None:
    """Dry-run replay: shadow check, translation and gates. Prints the real SQL, executes nothing."""
    ctx = Context.load(config)
    guard = ctx.guard()
    _warn(guard)
    guard.enforce(guard.scan_tree(workspace))
    rule = ctx.config.contract(contract) if contract else None
    scope = ctx.scope(workspace)
    with open_sandbox(database(workspace), scope) as con:
        request = prepare(con, scope, ctx.rewriter, _read(source), rule)
    typer.echo(request.report.to_text(), err=True, nl=False)
    if not request.report.ok:
        raise typer.Exit(1)
    result = DryRunReplayExecutor(ctx.rewriter, allow_writes).replay(request)
    typer.echo(f"{result.status}: {result.detail}", err=True)
    typer.echo(request.real_sql, nl=False)


@command("env-wrap", context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
def env_wrap(
    argv: Annotated[list[str], typer.Argument(help="Command to run, after --")],
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
) -> None:
    """Run a command in the workspace with mock variables only. Not a filesystem sandbox."""
    ctx = Context.load(config)
    guard = ctx.guard()
    _warn(guard)
    guard.enforce(guard.scan_tree(workspace))
    env = wrapped_env(ctx.config, guard.real_values)
    raise typer.Exit(subprocess.run(argv, cwd=workspace, env=env, check=False).returncode)


@command(context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
def sandbox(
    argv: Annotated[list[str], typer.Argument(help="Command to run, after --")],
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    ro: Annotated[list[Path] | None, typer.Option(help="Extra path, read-only (repeatable)")] = None,
    rw: Annotated[list[Path] | None, typer.Option(help="Extra path, writable (repeatable)")] = None,
    net: Annotated[bool, typer.Option("--net", help="Allow the network")] = False,
) -> None:
    """Run a command that only sees the workspace: no home, no private files, no network."""
    ctx = Context.load(config)
    guard = ctx.guard()
    _warn(guard)
    guard.enforce(guard.scan_tree(workspace))
    env = wrapped_env(ctx.config, guard.real_values)
    raise typer.Exit(run_sandboxed(sandbox_command(argv, workspace, ctx.base, env, ro or (), rw or (), net)))


@command("review")
def review_(
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    apply: Annotated[bool, typer.Option("--apply", help="Write accepted files to the real project")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="With --apply: do not ask for each file")] = False,
) -> None:
    """Review the agent's work: changed files, checks, real translation and diff. The output is private."""
    ctx = Context.load(config)
    _warn(ctx.guard())
    manifest = workspace / "manifest.json"
    if manifest.is_file() and config.stat().st_mtime > manifest.stat().st_mtime:
        typer.echo("warning: the mapping changed after the workspace was generated; regenerate it", err=True)
    items = ctx.review(workspace)
    changed = [i for i in items if i.status != "unchanged"]
    typer.echo(f"{len(items)} file(s): {len(changed)} changed")
    for stray in stray_queries(workspace):
        typer.echo(f"   not reviewed: {stray} is outside sql/, move it there to review it")
    failed = False
    for item in changed:
        typer.echo(
            f"\n== {item.status.upper()}  {item.name}" + (f"  ->  {item.target}" if item.target else "")
        )
        if item.status == "deleted":
            typer.echo("   deleted by the agent; the real file is left untouched")
            continue
        assert item.report is not None
        typer.echo(item.report.to_text(), nl=False)
        if item.error:
            typer.echo(f"   translation refused: {item.error}")
        typer.echo(item.diff or "   (no difference with the real file)")
        failed |= not item.applicable
        if apply and item.applicable and item.diff and (yes or typer.confirm(f"write {item.target}?")):
            typer.echo(f"   written: {ctx.apply(workspace, item)}")
    if failed:
        raise typer.Exit(1)


def _state_dir() -> Path:
    path = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "shadowmap"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _running_gui() -> tuple[int, str] | None:
    """Port and token of a page server already running for this user, if it still answers."""
    import http.client

    state = _state_dir() / "gui.json"
    try:
        data = json.loads(state.read_text(encoding="utf-8"))
        port, token = int(data["port"]), str(data["token"])
        con = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        con.request("GET", "/api/projects", headers={"X-Shadowmap-Token": token})
        if con.getresponse().status == 200:
            return port, token
    except (OSError, ValueError, KeyError, TypeError):
        pass
    state.unlink(missing_ok=True)
    return None


@command()
def gui(
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="Mapping to open (registered if new)")
    ] = None,
    workspace: Annotated[Path | None, typer.Option("--workspace", "-w", help="Its agent workspace")] = None,
    port: Annotated[int, typer.Option(help="Local port, 0 picks a free one")] = 0,
    browser: Annotated[bool, typer.Option("--browser/--no-browser", help="Open the page")] = True,
) -> None:
    """Local web page to manage every project: create, generate, review, rename. Shows real names."""
    import webbrowser
    from urllib.parse import quote

    from .gui import Gui
    from .projects import Registry

    registry = Registry()
    if config is None and DEFAULT_CONFIG.is_file():
        config = DEFAULT_CONFIG
    fragment = ""
    if config is not None:
        Context.load(config)  # fails early on an invalid mapping
        project = registry.ensure(config, workspace or config.resolve().parent / DEFAULT_WORKSPACE)
        fragment = f"#project={quote(project.name)}"
    if running := _running_gui():
        url = f"http://127.0.0.1:{running[0]}/?t={running[1]}{fragment}"
        typer.echo(url)
        typer.echo("The page server was already running: opening it.", err=True)
        if browser:
            webbrowser.open(url)
        return
    page = Gui(registry)
    server = page.server(port)
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={page.token}{fragment}"
    state = _state_dir() / "gui.json"
    fd = os.open(state, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"port": server.server_address[1], "token": page.token, "pid": os.getpid()}, f)
    typer.echo(url)
    typer.echo("Ctrl+C, or Quit in the page, stops the server.", err=True)
    if browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.unlink(missing_ok=True)


@command(real_side=False)
def doctor() -> None:
    """Check that this machine can run shadowmap and its sandboxed agent."""
    from .doctor import checks

    failed = False
    for check in checks():
        mark = "ok  " if check.ok else ("FAIL" if check.required else "warn")
        typer.echo(f"{mark}  {check.name}: {check.detail}")
        if not check.ok:
            typer.echo(f"      fix: {check.fix}")
            failed |= check.required
    if failed:
        raise typer.Exit(1)


projects_app = typer.Typer(help="Projects known to this machine (paths only).", no_args_is_help=False)
app.add_typer(projects_app, name="projects")


@projects_app.callback(invoke_without_command=True)
def projects_list(ctx: typer.Context) -> None:
    """List the projects."""
    if marker := agent_session():
        typer.echo(f"error: {REFUSAL.format(marker)}", err=True)
        raise typer.Exit(2)
    if ctx.invoked_subcommand:
        return
    from .projects import Registry

    items = Registry().load()
    if not items:
        typer.echo("no project yet: `shadowmap gui` creates one, or `shadowmap projects add`")
    for p in items:
        typer.echo(f"{p.name}\n  mapping:   {p.config}\n  workspace: {p.workspace}")


@projects_app.command("add")
def projects_add(
    name: Annotated[str, typer.Argument(help="Project name")],
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: Annotated[Path | None, typer.Option("--workspace", "-w")] = None,
) -> None:
    """Register an existing mapping."""
    from .projects import Registry

    try:
        Context.load(config)
        p = Registry().add(name, config, workspace or config.resolve().parent / DEFAULT_WORKSPACE)
    except ShadowmapError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"registered {p.name}")


@projects_app.command("remove")
def projects_remove(name: Annotated[str, typer.Argument(help="Project name")]) -> None:
    """Forget a project. Its files are left untouched."""
    from .projects import Registry

    try:
        Registry().remove(name)
    except ShadowmapError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2) from e
    typer.echo(f"forgot {name}; its files are left untouched")


@command("import-ddl")
def import_ddl(
    ddl: Annotated[Path, typer.Argument(help="DDL of another database (CREATE TABLE statements)")],
    config: ConfigOpt = DEFAULT_CONFIG,
    dialect: Annotated[str, typer.Option(help="Dialect of that database")] = "postgres",
    default_schema: Annotated[str, typer.Option(help="Schema of unqualified tables")] = "public",
) -> None:
    """Add the schemas of another database to the mapping, with their own dialect."""
    from .mapping_file import MappingFile

    mapping = MappingFile(config)
    tables, notes = mapping.import_ddl(
        ddl.read_text(encoding="utf-8"), dialect, default_schema, mapping.read()[1]
    )
    typer.echo(f"added {tables} table(s) from {ddl} ({dialect}); rename the fake names before `generate`")
    for note in notes:
        typer.echo(f"note: {note}", err=True)


@command("import-dbt")
def import_dbt(
    project_dir: Annotated[Path, typer.Argument(help="dbt project, after `dbt docs generate`")],
    config: ConfigOpt = DEFAULT_CONFIG,
    dialect: Annotated[str | None, typer.Option(help="SQL dialect; default: from the dbt adapter")] = None,
) -> None:
    """Draft the mapping of a dbt project's sources, its source names and its models as query files."""
    from ruamel.yaml.comments import CommentedMap

    from .dbt_import import read_project
    from .mapping_file import MappingFile

    project = read_project(project_dir.expanduser().resolve(), dialect)
    if not config.exists():
        draft = draft_mapping(project.ddl, project.dialect, "public")
        config.write_text(draft.to_yaml(), encoding="utf-8")
        config.chmod(0o600)
        notes = draft.notes
    else:
        mapping = MappingFile(config)
        _, notes = mapping.import_ddl(project.ddl, project.dialect, "public", mapping.read()[1])
    mapping = MappingFile(config)

    def change(doc: Any) -> None:
        if project.sources:
            sources = doc.setdefault("dbt_sources", CommentedMap())
            for k, v in project.sources.items():
                sources[k] = v
        if project.models:
            queries = doc.setdefault("queries", [])
            known = [q.get("path") if isinstance(q, dict) else q for q in queries]
            if project.models not in known:
                entry = CommentedMap()
                entry["path"], entry["dialect"] = project.models, project.dialect
                queries.append(entry)

    mapping._edit(mapping.read()[1], change)
    typer.echo(f"{config}: dbt sources drafted ({project.dialect}); rename the fake names before `generate`")
    for note in notes + project.notes:
        typer.echo(f"note: {note}", err=True)


@command("export-names")
def export_names(
    out: Annotated[Path, typer.Argument(help="CSV file to write (it holds real names: keep it private)")],
    config: ConfigOpt = DEFAULT_CONFIG,
) -> None:
    """Write every name as kind,scope,real,fake, to rename the fake names in a spreadsheet."""
    from .mapping_file import MappingFile

    out.write_text(MappingFile(config).export_csv(), encoding="utf-8")
    out.chmod(0o600)
    typer.echo(f"wrote {out}; edit the fake column, then `shadowmap import-names {out}`")


@command("import-names")
def import_names(
    source: Annotated[Path, typer.Argument(help="CSV written by export-names, with fake names edited")],
    config: ConfigOpt = DEFAULT_CONFIG,
) -> None:
    """Apply the fake names of a CSV; the whole mapping is validated before anything is written."""
    from .mapping_file import MappingFile

    mapping = MappingFile(config)
    count = mapping.import_csv(source.read_text(encoding="utf-8-sig"), mapping.read()[1])
    typer.echo(f"{count} fake name(s) changed" + ("; regenerate the workspace" if count else ""))


@command()
def scan(
    paths: Annotated[list[Path], typer.Argument(help="Files or folders to check before sharing them")],
    config: ConfigOpt = DEFAULT_CONFIG,
) -> None:
    """Look for real names, real values and secrets in any files (a notebook, a report, a repository)."""
    guard = Context.load(config).guard()
    findings = []
    for path in paths:
        if path.is_dir():
            findings += [replace(f, location=f"{path}/{f.location}") for f in guard.scan_tree(path)]
        elif path.is_file():
            findings += guard.scan_text(path.read_bytes().decode("utf-8", errors="replace"), str(path))
        else:
            raise ConfigError(f"{path} does not exist")
    for finding in findings:
        typer.echo(str(finding) + _finding_lines(guard, Path(finding.location), finding.kind))
    typer.echo(f"{len(findings)} finding(s)" if findings else "nothing found", err=True)
    if findings:
        raise typer.Exit(1)


def _finding_lines(guard: LeakGuard, path: Path, kind: str, most: int = 10) -> str:
    """Line numbers to look at in a text file: they say where, never what."""
    if not path.is_file() or path.suffix == ".duckdb":
        return ""
    text = path.read_bytes().decode("utf-8", errors="replace")
    hits = [
        n for n, line in enumerate(text.splitlines(), 1) if any(f.kind == kind for f in guard.scan_text(line))
    ]
    if not hits:
        return ""
    shown = ", ".join(map(str, hits[:most])) + (", ..." if len(hits) > most else "")
    return f", line {shown}" if len(hits) == 1 else f", lines {shown}"


@command(context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
def agent(
    argv: Annotated[
        list[str] | None, typer.Argument(help="Agent command, after --; default: agent.command")
    ] = None,
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    allow_host: Annotated[
        list[str] | None, typer.Option(help="Host reachable on port 443 (repeatable)")
    ] = None,
    ro: Annotated[list[Path] | None, typer.Option(help="Extra path, read-only (repeatable)")] = None,
) -> None:
    """Run a coding agent that sees only the workspace, its own home, and the model API."""
    ctx = Context.load(config)
    guard = ctx.guard()
    _warn(guard)
    guard.enforce(guard.scan_tree(workspace))
    argv = argv or ctx.config.agent.command
    if not argv:
        raise ConfigError("no agent command: give it after --, or set agent.command in the mapping")
    program = shutil.which(argv[0])
    if program is None:
        raise ConfigError(f"{argv[0]} not found")
    # The agent binary is often a symlink into its install directory: mount that directory, read-only.
    install = Path(program).resolve().parent
    home = agent_home(workspace)
    env = (
        wrapped_env(ctx.config, guard.real_values)
        | ctx.config.agent.env
        | {"PATH": f"{install}:/usr/bin:/bin"}
    )
    hosts = [*ctx.config.agent.hosts, *(allow_host or [])]
    if not hosts:
        typer.echo("warning: no host allowed (agent.hosts or --allow-host): the agent runs offline", err=True)
    with tempfile.TemporaryDirectory(prefix="shadowmap-") as tmp:
        proxy = AllowlistProxy(Path(tmp) / "proxy.sock", hosts)
        proxy.start()
        try:
            extra = [install, *(ro or [])]
            cmd = sandbox_command(
                [str(Path(program).resolve()), *argv[1:]],
                workspace,
                ctx.base,
                env,
                extra,
                (),
                proxy=proxy.socket_path,
                home=home,
            )
            code = run_sandboxed(cmd)
        finally:
            proxy.close()
    if proxy.denied:
        typer.echo(f"blocked connections: {', '.join(sorted(proxy.denied))}", err=True)
    raise typer.Exit(code)


def agent_home(workspace: Path) -> Path:
    """One persistent home per workspace, outside it and outside the user's own configuration."""
    digest = hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()[:16]
    home = (
        Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
        / "shadowmap"
        / "agents"
        / digest
    )
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return home


@command("serve-mcp", real_side=False)
def serve_mcp(config: ConfigOpt = DEFAULT_CONFIG, workspace: WorkspaceOpt = DEFAULT_WORKSPACE) -> None:
    """Serve agent-safe tools over MCP (stdio)."""
    ctx = Context.load(config, agent_safe=True)
    guard = ctx.guard()
    scope = ctx.scope(workspace)
    lineage = Lineage.build(scope, ctx.triples(ctx.queries_within(set(scope.tables))), ctx.rewriter)
    server = McpServer(scope, database(workspace), ctx.rewriter, lineage, guard)
    server.serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    app()
