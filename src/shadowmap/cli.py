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
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

import duckdb
import typer

from .config import ShadowConfig, TableKey, load_config, sql_files
from .contracts import Report, check_query, check_tables
from .ddl_import import draft_mapping
from .env_guard import LeakGuard, real_env_values, wrapped_env
from .errors import ConfigError, ShadowmapError, UnknownIdentifierError
from .lineage import Lineage
from .mcp_server import McpServer
from .proxy import AllowlistProxy
from .pseudonyms import PseudonymStore
from .replay import DryRunReplayExecutor, prepare
from .review import mark_applied, review, save_baseline
from .rewriter import Rewriter
from .sandbox import run_sandboxed, sandbox_command
from .synth_db import open_sandbox
from .workspace import DATABASE, MANIFEST, build_workspace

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
DEFAULT_CONFIG = Path("shadowmap.yaml")
DEFAULT_WORKSPACE = Path("workspace")


@dataclass
class Context:
    config: ShadowConfig
    base: Path
    rewriter: Rewriter

    @classmethod
    def load(cls, path: Path, agent_safe: bool = False) -> Context:
        config = load_config(path)
        if not agent_safe and (marker := agent_session(config.agent.markers)):
            raise ConfigError(REFUSAL.format(marker))
        base = path.resolve().parent
        return cls(
            config, base, Rewriter(config, PseudonymStore.load(base / ".shadowmap" / "pseudonyms.json"))
        )

    def guard(self, quiet: bool = False) -> LeakGuard:
        """`quiet`: the command may run on the agent side, so warnings must not name anything."""
        guard = LeakGuard(self.config, real_env_values(self.config, self.base))
        if quiet:
            return guard
        if guard.unchecked:
            typer.echo(
                f"warning: real values too short to be searched: {', '.join(guard.unchecked)}", err=True
            )
        if guard.unscanned:
            # Printing names is fine here: these commands run on the real side, in the user's terminal.
            names = ", ".join(guard.unscanned)
            typer.echo(f"warning: real names too common to be searched in text files: {names}", err=True)
        return guard

    def query_paths(self) -> dict[str, Path]:
        out: dict[str, Path] = {}
        for path in sql_files(self.config, self.base):
            if path.stem in out:
                raise ConfigError(f"two query files are named {path.stem!r}")
            out[path.stem] = path
        return out

    def queries(self) -> dict[str, str]:
        return {stem: path.read_text(encoding="utf-8") for stem, path in self.query_paths().items()}

    def queries_within(self, tables: set[TableKey]) -> dict[str, str]:
        """Queries whose every table is available."""
        return {
            name: sql
            for name, sql in self.queries().items()
            if all(s.reads <= tables for s in self.rewriter.analyze(sql, "real"))
        }

    def lineage(self) -> Lineage:
        return Lineage.build(self.config, self.queries().items(), self.rewriter)

    def scope(self, workspace: Path) -> ShadowConfig:
        """Mapping restricted to the tables the workspace was generated with (it may be a slice)."""
        try:
            data = json.loads((workspace / MANIFEST).read_text(encoding="utf-8"))
            names = {t["table"] for t in data["tables"]}
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise ConfigError(f"{workspace} has no valid manifest, run `shadowmap generate` first") from e
        return self.config.subset(
            {k for k, (s, t) in self.config.tables.items() if f"{s.fake}.{t.fake}" in names}
        )


MARKERS_VARIABLE = "SHADOWMAP_AGENT_MARKERS"
REFUSAL = (
    "this command reads the real side and an agent session is detected ({}). "
    "Run it yourself in a terminal outside the agent."
)


def agent_session(markers: list[str] | tuple[str, ...] = ()) -> str | None:
    """Name of the first marker variable present: markers come from the config and SHADOWMAP_AGENT_MARKERS."""
    names = [*markers, *os.environ.get(MARKERS_VARIABLE, "").replace(",", " ").split()]
    return next((n for n in names if n in os.environ), None)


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
                typer.echo(f"error: {e}", err=True)
                raise typer.Exit(2) from e

        app.command(*args, **kwargs)(run)
        return fn

    return wrap


def _read(source: str) -> str:
    return sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")


def _write(text: str, out: Path | None) -> None:
    if out is None:
        typer.echo(text, nl=False)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


def _database(workspace: Path) -> Path:
    path = workspace / DATABASE
    if not path.is_file():
        raise ConfigError(f"{path} not found, run `shadowmap generate` first")
    return path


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
        typer.echo(f"created {path}")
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
    queries, scope = ctx.queries(), ctx.config
    if table:
        part = Lineage.build(ctx.config, queries.items(), ctx.rewriter).slice(table, depth)
        scope = ctx.config.subset(part.tables)
        queries = ctx.queries_within(part.tables)
    # The guard and the rewriter keep the full vocabulary, even when the workspace is a slice.
    guard = ctx.guard()
    counts = build_workspace(scope, out, ctx.base, guard.real_values, queries, ctx.rewriter, guard, force)
    ctx.rewriter.store.save()
    paths = ctx.query_paths()
    save_baseline(ctx.base, out, {stem: paths[stem] for stem in queries}, ctx.rewriter)
    for name, n in counts.items():
        typer.echo(f"{name}: {n} rows")
    typer.echo(f"{len(queries)} query file(s), leak scan passed, workspace ready: {out}")


@command()
def rewrite(
    source: Annotated[str, typer.Argument(help="Real SQL file, or - for stdin")],
    config: ConfigOpt = DEFAULT_CONFIG,
    out: Annotated[Path | None, typer.Option("--out", "-o")] = None,
) -> None:
    """Translate real SQL to mock SQL (forward)."""
    ctx = Context.load(config)
    text = ctx.rewriter.forward(_read(source))
    guard = ctx.guard()
    guard.enforce(guard.scan_text(text, "rewritten SQL"))
    ctx.rewriter.store.save()
    _write(text, out)


def _reason(error: Exception) -> str:
    """Category of a failure that names nothing real: safe to share."""
    kind = type(error).__name__
    if isinstance(error, UnknownIdentifierError) and str(error).startswith("function "):
        return f"{kind} (function)"
    return kind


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
    paths = sources or list(ctx.query_paths().values())
    reasons: dict[str, int] = {}
    failures: list[tuple[Path, str]] = []
    for path in paths:
        try:
            ctx.rewriter.forward(path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001 - any failure is counted, none stops the run
            reason = _reason(e)
            reasons[reason] = reasons.get(reason, 0) + 1
            failures.append((path, f"{reason}: {e}"))
    typer.echo(f"{len(paths) - len(failures)}/{len(paths)} file(s) translated")
    for reason, count in sorted(reasons.items(), key=lambda r: -r[1]):
        typer.echo(f"  {count:>4}  {reason}")
    if details:
        for path, message in failures:
            typer.echo(f"\n{path}\n  {message}", err=True)
    if failures:
        raise typer.Exit(1)


@command()
def reverse(
    source: Annotated[str, typer.Argument(help="Mock SQL file, or - for stdin")],
    config: ConfigOpt = DEFAULT_CONFIG,
    out: Annotated[Path | None, typer.Option("--out", "-o")] = None,
    against: Annotated[Path | None, typer.Option(help="Real SQL file: print a unified diff instead")] = None,
) -> None:
    """Translate mock SQL back to real SQL. The output is private."""
    ctx = Context.load(config)
    text = ctx.rewriter.reverse(_read(source))
    if against:
        before = ctx.rewriter.normalize(against.read_text(encoding="utf-8"))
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
    guard = ctx.guard(quiet=True)
    guard.enforce(guard.scan_tree(workspace))
    if contract and len(sources or []) != 1:
        raise ConfigError("--contract needs exactly one query")
    reports = []
    scope = ctx.scope(workspace)
    with open_sandbox(_database(workspace), scope) as con:
        if not sources:
            reports.append(check_tables(con, scope))
        known = {c.name for c in ctx.config.contracts}
        for source in sources or []:
            name = contract or Path(source).stem
            rule = ctx.config.contract(name) if contract or name in known else None
            reports.append(check_query(con, scope, _read(source), rule, ctx.rewriter, source))
    _finish(reports, as_json)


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
    guard.enforce(guard.scan_tree(workspace))
    rule = ctx.config.contract(contract) if contract else None
    scope = ctx.scope(workspace)
    with open_sandbox(_database(workspace), scope) as con:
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
    guard.enforce(guard.scan_tree(workspace))
    env = wrapped_env(ctx.config, guard.real_values)
    raise typer.Exit(run_sandboxed(sandbox_command(argv, workspace, ctx.base, env, ro or (), rw or (), net)))


def _review_items(ctx: Context, workspace: Path, quiet: bool = False) -> list:
    guard = ctx.guard(quiet)
    guard.enforce(guard.scan_tree(workspace))
    scope = ctx.scope(workspace)
    paths = list(ctx.query_paths().values())
    new_dir = paths[0].parent if paths else ctx.base / "sql"
    with open_sandbox(_database(workspace), scope) as con:
        return review(scope, ctx.rewriter, con, workspace, ctx.base, new_dir)


@command("review")
def review_(
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    apply: Annotated[bool, typer.Option("--apply", help="Write accepted files to the real project")] = False,
    yes: Annotated[bool, typer.Option("--yes", help="With --apply: do not ask for each file")] = False,
) -> None:
    """Review the agent's work: changed files, checks, real translation and diff. The output is private."""
    ctx = Context.load(config)
    items = _review_items(ctx, workspace)
    changed = [i for i in items if i.status != "unchanged"]
    typer.echo(f"{len(items)} file(s): {len(changed)} changed")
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
            assert item.target is not None
            item.target.parent.mkdir(parents=True, exist_ok=True)
            item.target.write_text(item.real_sql, encoding="utf-8")
            mark_applied(ctx.base, workspace, item)
            typer.echo(f"   written: {item.target}")
    if failed:
        raise typer.Exit(1)


@command()
def gui(
    config: ConfigOpt = DEFAULT_CONFIG,
    workspace: WorkspaceOpt = DEFAULT_WORKSPACE,
    port: Annotated[int, typer.Option(help="Local port, 0 picks a free one")] = 0,
) -> None:
    """Local web page to review and apply the agent's work, and to rename the mapping. Shows real names."""
    from .gui import Gui

    Context.load(config)  # fails early on an invalid mapping or under an agent
    page = Gui(
        config, workspace, config.resolve().parent, lambda: _review_items(Context.load(config), workspace)
    )
    server = page.server(port)
    typer.echo(f"http://127.0.0.1:{server.server_address[1]}/?t={page.token}")
    typer.echo("Open this address in your browser. Ctrl+C stops the server.", err=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@command(context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False})
def agent(
    argv: Annotated[list[str], typer.Argument(help="Agent command, after --")],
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
    guard.enforce(guard.scan_tree(workspace))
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
    guard = ctx.guard(quiet=True)
    scope = ctx.scope(workspace)
    lineage = Lineage.build(scope, ctx.queries_within(set(scope.tables)).items(), ctx.rewriter)
    server = McpServer(scope, _database(workspace), ctx.rewriter, lineage, guard)
    server.serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    app()
