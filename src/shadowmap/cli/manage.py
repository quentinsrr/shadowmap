"""Commands that manage projects and mappings: review, gui, doctor, projects, imports and exports."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any

import typer

from ..ddl_import import draft_mapping
from ..errors import ShadowmapError
from ..project import REFUSAL, Context, agent_session
from ..review import stray_queries
from .base import DEFAULT_CONFIG, DEFAULT_WORKSPACE, ConfigOpt, WorkspaceOpt, _warn, app, command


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

    from ..gui import Gui
    from ..projects import Registry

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
    from ..doctor import checks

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
    from ..projects import Registry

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
    from ..projects import Registry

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
    from ..projects import Registry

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
    from ..mapping_file import MappingFile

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

    from ..dbt_import import read_project
    from ..mapping_file import MappingFile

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
    from ..mapping_file import MappingFile

    out.write_text(MappingFile(config).export_csv(), encoding="utf-8")
    out.chmod(0o600)
    typer.echo(f"wrote {out}; edit the fake column, then `shadowmap import-names {out}`")


@command("import-names")
def import_names(
    source: Annotated[Path, typer.Argument(help="CSV written by export-names, with fake names edited")],
    config: ConfigOpt = DEFAULT_CONFIG,
) -> None:
    """Apply the fake names of a CSV; the whole mapping is validated before anything is written."""
    from ..mapping_file import MappingFile

    mapping = MappingFile(config)
    count = mapping.import_csv(source.read_text(encoding="utf-8-sig"), mapping.read()[1])
    typer.echo(f"{count} fake name(s) changed" + ("; regenerate the workspace" if count else ""))
