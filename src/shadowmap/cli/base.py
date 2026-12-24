"""The command line application, its `command` decorator, shared options and file helpers."""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Annotated, Any

import duckdb
import typer

from ..env_guard import LeakGuard
from ..errors import ConfigError, ShadowmapError, describe
from ..project import REFUSAL, agent_session, guard_warnings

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
                typer.echo(f"error: {describe(e)}", err=True)
                raise typer.Exit(2) from e

        app.command(*args, **kwargs)(run)
        return fn

    return wrap


def _warn(guard: LeakGuard) -> None:
    # Printing names is fine here: these commands run on the real side, in the user's terminal.
    for line in guard_warnings(guard):
        typer.echo(f"warning: {line}", err=True)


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
