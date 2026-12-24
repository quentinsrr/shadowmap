"""Commands that run or serve the agent: env-wrap, sandbox, scan, agent, serve-mcp."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import typer

from ..env_guard import LeakGuard, wrapped_env
from ..errors import ConfigError
from ..lineage import Lineage
from ..mcp_server import McpServer
from ..project import Context, database
from ..proxy import AllowlistProxy
from ..sandbox import run_sandboxed, sandbox_command
from .base import DEFAULT_CONFIG, DEFAULT_WORKSPACE, ConfigOpt, WorkspaceOpt, _warn, app, command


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
