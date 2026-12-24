"""Commands that translate, generate and check: init, generate, rewrite, reverse, slice, validate."""

from __future__ import annotations

import difflib
import json
import secrets
from pathlib import Path
from typing import Annotated

import typer

from ..contracts import Report, check_mongo, check_properties, check_query, check_tables
from ..ddl_import import draft_mapping
from ..errors import ConfigError
from ..project import Context, database, query_sources_dialect
from ..replay import DryRunReplayExecutor, prepare
from ..synth_db import open_sandbox
from .base import (
    DEFAULT_CONFIG,
    DEFAULT_WORKSPACE,
    TEMPLATE,
    ConfigOpt,
    DialectOpt,
    Direction,
    Format,
    WorkspaceOpt,
    _read,
    _warn,
    _write,
    command,
)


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
    from ..mongo_eval import run_query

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
