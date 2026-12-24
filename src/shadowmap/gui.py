"""Local web interface for the real side: projects, overview, review, mapping, sources and settings.

It shows real names, so it runs only on the user's machine:
- it listens on 127.0.0.1;
- every request needs a random token, so another website open in the browser cannot call it;
- the Host header must name the loopback address, which blocks DNS rebinding;
- everything the agent wrote is shown as text, never as HTML;
- writes are serialised, and a mapping edited elsewhere since the page loaded is never overwritten.
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .doctor import checks as doctor_checks
from .doctor import in_terminal, shadowmap_argv
from .errors import ConfigError, NotGeneratedError, ShadowmapError, describe
from .mapping_file import Conflict, MappingFile
from .project import REFUSAL, Context, agent_session, guard_warnings
from .projects import Registry, browse, create_project
from .review import FileReview, load_baseline
from .workspace import MANIFEST

MAX_BODY = 1 << 20
TOKEN_HEADER = "X-Shadowmap-Token"
PROJECT_HEADER = "X-Shadowmap-Project"
PLACEHOLDER = re.compile(r"^(s\d+|t\d{2,}|c\d{2,})$")


def _item(item: FileReview, workspace: Path) -> dict[str, Any]:
    fake = workspace / "sql" / item.name
    return {
        "name": item.name,
        "status": item.status,
        "target": str(item.target) if item.target else "",
        "report": item.report.to_text() if item.report else "",
        "checks": [c.model_dump() for c in item.report.checks] if item.report else [],
        "ok": bool(item.report and item.report.ok),
        "error": item.error,
        "fake_sql": fake.read_text(encoding="utf-8") if fake.is_file() and not fake.is_symlink() else "",
        "real_sql": item.real_sql,
        "diff": item.diff,
        "applicable": item.applicable and bool(item.diff),
        "dialect": item.dialect,
    }


def _time(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")


class ProjectView:
    """One registered project. Each request loads the mapping again: it may change while the page is open."""

    def __init__(self, mapping: Path, workspace: Path, lock: threading.Lock) -> None:
        self.mapping_path = mapping.resolve()
        self.workspace = workspace.resolve()
        self.mapping = MappingFile(self.mapping_path)
        self.lock = lock

    def context(self) -> Context:
        return Context.load(self.mapping_path)

    # ---- read ----------------------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        ctx = self.context()
        manifest = self.workspace / MANIFEST
        workspace: dict[str, Any] = {"path": str(self.workspace), "generated": manifest.is_file()}
        if manifest.is_file():
            data = json.loads(manifest.read_text(encoding="utf-8"))
            workspace |= {
                "generated_at": _time(manifest),
                "tables": [t["table"] for t in data.get("tables", [])],
                "rows": sum(int(t.get("rows", 0)) for t in data.get("tables", [])),
                "stale": self.mapping_path.stat().st_mtime > manifest.stat().st_mtime,
            }
            try:
                workspace["files"] = len(load_baseline(ctx.base, self.workspace)["files"])
            except (ShadowmapError, OSError, ValueError):
                workspace["files"] = None
        names = self.mapping.rows()["rows"]
        config = ctx.config
        try:
            queries: int | str = len(ctx.query_paths())
        except ConfigError as e:
            queries = str(e)
        databases: dict[str, int] = {}
        for schema in config.schemas:
            dialect = config.schema_dialect(schema)
            databases[dialect] = databases.get(dialect, 0) + len(schema.tables)
        status = {
            "version": __version__,
            "mapping": {
                "path": str(self.mapping_path),
                "modified_at": _time(self.mapping_path),
                "dialect": config.real_dialect,
                "databases": databases,
                "schemas": len(config.schemas),
                "tables": len(config.tables),
                "columns": sum(len(t.columns) for _, t in config.tables.values()),
                "env": len(config.env),
                "risky": sum(1 for r in names if r["warnings"]),
                "queries": queries,
            },
            "fake_tables": sorted(t.fake for _, t in config.tables.values()),
            "workspace": workspace,
            "guard": guard_warnings(ctx.guard()),
            "agent": {"command": config.agent.command, "hosts": config.agent.hosts},
        }
        status["steps"] = self.steps(status, config)
        return status

    def review(self) -> list[dict[str, Any]]:
        return [_item(i, self.workspace) for i in self.context().review(self.workspace)]

    def steps(self, status: dict[str, Any], config: Any) -> list[dict[str, Any]]:
        """What is done and what comes next, in order."""

        def step(name: str, view: str, state: str, detail: str) -> dict[str, Any]:
            return {"name": name, "view": view, "state": state, "detail": detail}

        names = self.mapping.rows()["rows"]
        risky = sum(1 for r in names if r["warnings"])
        placeholders = sum(1 for r in names if PLACEHOLDER.match(r["fake"]))
        if risky:
            mapping = step("Mapping", "mapping", "warn", f"{risky} fake name(s) may reveal the real one")
        elif placeholders:
            detail = (
                f"{placeholders} placeholder name(s) like t01: rename them so the agent reads clear names"
            )
            mapping = step("Mapping", "mapping", "todo", detail)
        else:
            mapping = step("Mapping", "mapping", "done", "fake names checked")

        queries = status["mapping"]["queries"]
        if isinstance(queries, str):
            sources = step("Real query files", "sources", "warn", queries)
        elif queries:
            sources = step("Real query files", "sources", "done", f"{queries} file(s)")
        else:
            sources = step("Real query files", "sources", "todo", "optional: the SQL the agent will work on")

        ws = status["workspace"]
        if not ws["generated"]:
            workspace = step("Workspace", "overview", "todo", "generate it")
        elif ws.get("stale"):
            workspace = step("Workspace", "overview", "warn", "older than the mapping: regenerate it")
        else:
            workspace = step("Workspace", "overview", "done", "up to date")

        broken = [c for c in doctor_checks() if c.required and not c.ok]
        fixes = "; ".join(f"{c.name}: {c.fix}" for c in broken)
        machine = step("Machine", "settings", "warn" if broken else "done", fixes or "sandbox ready")

        ready = bool(config.agent.command and config.agent.hosts)
        detail = "ready to start" if ready else "set its command and the hosts it may reach in Settings"
        agent = step("Agent", "settings", "done" if ready else "todo", detail)
        return [mapping, sources, workspace, machine, agent]

    def start_agent(self) -> dict[str, Any]:
        ctx = self.context()
        if not (self.workspace / MANIFEST).is_file():
            raise ConfigError("generate the workspace first")
        if not ctx.config.agent.command:
            raise ConfigError("set the agent command in Settings first")
        argv = [*shadowmap_argv(), "agent", "-c", str(self.mapping_path), "-w", str(self.workspace)]
        command = in_terminal(argv, f"agent · {self.workspace.name}")
        subprocess.Popen(  # noqa: S603 - fixed program, arguments from the user's own mapping
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(self.workspace),
        )
        return {"started": True, "terminal": command[0]}

    # ---- write ---------------------------------------------------------------------------------
    def apply(self, names: list[str]) -> list[str]:
        """Apply the named files, each only if it is still ready after a fresh review."""
        with self.lock:
            ctx = self.context()
            items = {i.name: i for i in ctx.review(self.workspace)}
            ready = []
            for name in names:
                item = items.get(name)
                if item is None or not item.applicable or not item.diff:
                    raise ConfigError(f"{name} cannot be applied any more: refresh the review")
                ready.append(item)
            return [str(ctx.apply(self.workspace, item)) for item in ready]

    def generate(self, table: str | None, depth: int) -> dict[str, Any]:
        if depth < 0 or depth > 20:
            raise ConfigError("depth must be between 0 and 20")
        with self.lock:
            counts, files = self.context().generate(self.workspace, table or None, depth, force=True)
        return {"tables": counts, "files": files}

    def coverage(self) -> dict[str, Any]:
        ctx = self.context()
        result = ctx.coverage()
        return {
            "total": result.total,
            "translated": result.total - len(result.failures),
            "kinds": result.kinds,
            "failures": [
                {
                    "path": str(f.path.relative_to(ctx.base))
                    if f.path.is_relative_to(ctx.base)
                    else str(f.path),
                    "kind": f.kind,
                    "message": f.message,
                }
                for f in result.failures
            ],
        }

    def rename(self, changes: list[dict[str, Any]], version: str) -> dict[str, Any]:
        with self.lock:
            return {"saved": self.mapping.rename(changes, version)}

    def import_csv(self, text: str, version: str) -> dict[str, Any]:
        with self.lock:
            return {"saved": self.mapping.import_csv(text, version)}

    def save_settings(self, values: dict[str, Any], version: str) -> dict[str, Any]:
        with self.lock:
            self.mapping.save_settings(values, version)
        return {"saved": True}

    def import_ddl(self, data: dict[str, Any]) -> dict[str, Any]:
        ddl = Path(str(data.get("ddl", ""))).expanduser()
        if not ddl.is_file():
            raise ConfigError(f"DDL file {ddl} does not exist")
        with self.lock:
            tables, notes = self.mapping.import_ddl(
                ddl.read_text(encoding="utf-8"),
                str(data.get("dialect") or "postgres"),
                str(data.get("default_schema") or "public"),
                str(data.get("version", "")),
            )
        return {"tables": tables, "notes": notes}


def _folder(value: Any) -> Path | None:
    text = str(value or "").strip()
    return Path(text).expanduser() if text else None


class Gui:
    """Every project of the registry, served on one local port."""

    def __init__(self, registry: Registry | None = None, token: str | None = None) -> None:
        self.registry = registry or Registry()
        self.token = token or secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.stop: Callable[[], None] | None = None

    def project(self, name: str) -> ProjectView:
        if not name:
            raise ConfigError("no project selected")
        project = self.registry.get(name)
        if agent := agent_session():
            raise ConfigError(REFUSAL.format(agent))
        return ProjectView(Path(project.config), Path(project.workspace), self.lock)

    def projects(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self.registry.load()]

    def add(self, data: dict[str, Any]) -> dict[str, Any]:
        config = Path(str(data.get("config", ""))).expanduser()
        with self.lock:
            project = self.registry.add(
                str(data.get("name", "")),
                config,
                _folder(data.get("workspace")) or config.parent / "workspace",
            )
        return project.to_dict()

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            project, notes = create_project(
                self.registry,
                str(data.get("name", "")),
                Path(str(data.get("directory", ""))),
                [dict(d) for d in data.get("databases", [])],
                [dict(q) for q in data.get("queries", [])],
                _folder(data.get("workspace")),
            )
        return {"project": project.to_dict(), "notes": notes}

    def update(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data.get("name", ""))
        with self.lock:
            current = self.registry.get(name)
            project = self.registry.update(
                name,
                str(data.get("new_name") or name),
                Path(str(data.get("config") or current.config)),
                _folder(data.get("workspace")) or Path(current.workspace),
            )
        return project.to_dict()

    def remove(self, name: str) -> dict[str, Any]:
        with self.lock:
            self.registry.remove(name)
        return {"removed": name}

    def shutdown(self) -> dict[str, Any]:
        if self.stop:
            threading.Thread(target=self.stop, daemon=True).start()
        return {"stopping": True}

    def server(self, port: int = 0) -> ThreadingHTTPServer:
        server = GuiServer(port, self)
        server.daemon_threads = True
        self.stop = server.shutdown
        return server


PAGE = resources.files("shadowmap").joinpath("gui.html")


@dataclass
class Call:
    """One API request: the page's server state, the selected project, and the request arguments."""

    gui: Gui
    project_name: str
    query: dict[str, list[str]] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)

    def project(self) -> ProjectView:
        return self.gui.project(self.project_name)

    def arg(self, key: str) -> str:
        return (self.query.get(key) or [""])[0]

    @property
    def version(self) -> str:
        return str(self.data.get("version", ""))


Route = Callable[[Call], Any]
GET: dict[str, Route] = {}
POST: dict[str, Route] = {}


def get(path: str) -> Callable[[Route], Route]:
    def register(route: Route) -> Route:
        GET[path] = route
        return route

    return register


def post(path: str) -> Callable[[Route], Route]:
    def register(route: Route) -> Route:
        POST[path] = route
        return route

    return register


# ---- GET routes ---------------------------------------------------------------------------------


@get("/api/projects")
def _projects(c: Call) -> Any:
    return c.gui.projects()


@get("/api/fs")
def _fs(c: Call) -> Any:
    return browse(c.arg("path"), c.arg("show") or "all")


@get("/api/status")
def _status(c: Call) -> Any:
    return c.project().status()


@get("/api/review")
def _review(c: Call) -> Any:
    return c.project().review()


@get("/api/mapping")
def _mapping(c: Call) -> Any:
    return c.project().mapping.rows()


@get("/api/mapping/csv")
def _mapping_csv(c: Call) -> Any:
    return {"csv": c.project().mapping.export_csv()}


@get("/api/settings")
def _settings(c: Call) -> Any:
    return c.project().mapping.settings()


@get("/api/doctor")
def _doctor(c: Call) -> Any:
    return [check.to_dict() for check in doctor_checks()]


# ---- POST routes --------------------------------------------------------------------------------


@post("/api/projects/add")
def _add(c: Call) -> Any:
    return c.gui.add(c.data)


@post("/api/projects/create")
def _create(c: Call) -> Any:
    return c.gui.create(c.data)


@post("/api/projects/update")
def _update(c: Call) -> Any:
    return c.gui.update(c.data)


@post("/api/projects/remove")
def _remove(c: Call) -> Any:
    return c.gui.remove(str(c.data.get("name", "")))


@post("/api/shutdown")
def _shutdown(c: Call) -> Any:
    return c.gui.shutdown()


@post("/api/apply")
def _apply(c: Call) -> Any:
    return {"written": c.project().apply([str(n) for n in c.data.get("names", [])])}


@post("/api/generate")
def _generate(c: Call) -> Any:
    return c.project().generate(c.data.get("table"), int(c.data.get("depth", 1)))


@post("/api/coverage")
def _coverage(c: Call) -> Any:
    return c.project().coverage()


@post("/api/mapping")
def _rename(c: Call) -> Any:
    return c.project().rename(list(c.data.get("changes", [])), c.version)


@post("/api/mapping/csv")
def _import_csv(c: Call) -> Any:
    return c.project().import_csv(str(c.data.get("csv", "")), c.version)


@post("/api/settings")
def _save_settings(c: Call) -> Any:
    return c.project().save_settings(dict(c.data.get("values", {})), c.version)


@post("/api/databases/import")
def _import_ddl(c: Call) -> Any:
    return c.project().import_ddl(c.data)


@post("/api/agent/start")
def _start_agent(c: Call) -> Any:
    return c.project().start_agent()


class GuiServer(ThreadingHTTPServer):
    """The local HTTP server; its handler reaches the page's state through `gui`."""

    def __init__(self, port: int, gui: Gui) -> None:
        self.gui = gui
        super().__init__(("127.0.0.1", port), Handler)


class Handler(BaseHTTPRequestHandler):
    """Token, Host and content checks, then dispatch to the declared routes."""

    server: GuiServer  # pyright: ignore[reportIncompatibleVariableOverride]
    server_version = "shadowmap"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - quiet: URLs hold the token
        pass

    def _send(self, status: int, body: bytes, kind: str, nonce: str = "") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; img-src data:; frame-ancestors 'none'; form-action 'none'; "
            "base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _cookie(self) -> str:
        return f"shadowmap-{self.server.server_port}"

    def _allowed(self, page: bool = False) -> bool:
        """The API needs the token in a header: a cross-site request cannot set one.

        The page also accepts it in the URL (first visit) or in the cookie set then (reloads).
        """
        port = self.server.server_port
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self._json(HTTPStatus.FORBIDDEN, {"error": "unexpected Host header"})
            return False
        given = [self.headers.get(TOKEN_HEADER) or ""]
        if page:
            given.append((parse_qs(urlsplit(self.path).query).get("t") or [""])[0])
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie") or "")
            except CookieError:
                pass
            if self._cookie() in cookies:
                given.append(cookies[self._cookie()].value)
        if not any(secrets.compare_digest(g.encode(), self.server.gui.token.encode()) for g in given):
            self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
            return False
        return True

    def _call(self, query: dict[str, list[str]] | None = None, data: dict[str, Any] | None = None) -> Call:
        name = unquote(self.headers.get(PROJECT_HEADER) or "")
        return Call(self.server.gui, name, query or {}, data or {})

    def _run(self, route: Route | None, call: Call) -> None:
        if route is None:
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        try:
            self._json(HTTPStatus.OK, route(call))
        except Conflict as e:
            self._json(HTTPStatus.CONFLICT, {"error": str(e)})
        except NotGeneratedError as e:
            self._json(HTTPStatus.PRECONDITION_FAILED, {"error": str(e), "not_generated": True})
        except (ShadowmapError, OSError, ValueError, TypeError) as e:
            self._json(HTTPStatus.BAD_REQUEST, {"error": describe(e)})

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        route = url.path
        if not self._allowed(page=route == "/"):
            return
        if route == "/" and url.query:
            # First visit: keep the token in a cookie and out of the address bar and history.
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header(
                "Set-Cookie", f"{self._cookie()}={self.server.gui.token}; HttpOnly; SameSite=Strict; Path=/"
            )
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif route == "/":
            nonce = secrets.token_urlsafe(16)
            page = PAGE.read_text(encoding="utf-8")
            page = page.replace("{nonce}", nonce).replace("{token}", json.dumps(self.server.gui.token))
            self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8", nonce)
        else:
            self._run(GET.get(route), self._call(query=parse_qs(url.query)))

    def do_POST(self) -> None:  # noqa: N802
        if not self._allowed():
            return
        if (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSON only"})
            return
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if size < 0 or size > MAX_BODY:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "invalid request size"})
            return
        try:
            data = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
            return
        self._run(POST.get(urlsplit(self.path).path), self._call(data=data))
