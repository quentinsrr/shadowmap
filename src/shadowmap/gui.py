"""Local web interface for the real side: overview, review, mapping and settings.

It shows real names, so it runs only on the user's machine:
- it listens on 127.0.0.1;
- every request needs a random token, so another website open in the browser cannot call it;
- the Host header must name the loopback address, which blocks DNS rebinding;
- everything the agent wrote is shown as text, never as HTML;
- writes are serialised, and a mapping edited elsewhere since the page loaded is never overwritten.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from . import __version__
from .config import ShadowConfig
from .errors import ConfigError, ShadowmapError
from .project import Context, guard_warnings
from .review import FileReview, load_baseline
from .workspace import MANIFEST

MAX_BODY = 1 << 20
TOKEN_HEADER = "X-Shadowmap-Token"
DIALECTS = ("postgres", "oracle", "duckdb")
LISTS = ("queries", "safe_identifiers", "safe_literals", "allow_terms", "agent.markers", "agent.hosts")


class Conflict(ShadowmapError):
    """The mapping file changed since the page read it."""


# Words that name a kind of value, not a business: sharing them reveals nothing.
GENERIC = frozenset(
    "key url uri dsn date time name code type num count amount total status flag ref label value "
    "start end created updated".split()
)


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if len(t) >= 3 and t not in GENERIC}


def name_warnings(real: str, fake: str) -> list[str]:
    """Reasons why a fake name may still reveal the real one."""
    out = []
    if fake.lower() == real.lower():
        out.append("same as the real name")
    elif shared := sorted(_tokens(real) & _tokens(fake)):
        out.append(f"shares {', '.join(shared)} with the real name")
    elif len(fake) >= 4 and fake.lower() in real.lower():
        out.append("contained in the real name")
    return out


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


class MappingFile:
    """The mapping file, edited in place so that comments and layout survive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.width = 4096

    def read(self) -> tuple[str, str]:
        text = self.path.read_text(encoding="utf-8")
        return text, hashlib.sha256(text.encode()).hexdigest()[:16]

    def _edit(self, version: str, change: Callable[[Any], None]) -> None:
        text, current = self.read()
        if version != current:
            raise Conflict("the mapping file changed since this page loaded it: reload the page")
        doc = self.yaml.load(text)
        change(doc)
        buffer = io.StringIO()
        self.yaml.dump(doc, buffer)
        new = buffer.getvalue()
        try:
            ShadowConfig.model_validate(yaml.safe_load(new))
        except ValidationError as e:
            raise ConfigError("; ".join(_message(err) for err in e.errors())) from e
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".shadowmap-", suffix=".yaml")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new)
            os.chmod(tmp, self.path.stat().st_mode & 0o777)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- names ---------------------------------------------------------------------------------
    def rows(self) -> dict[str, Any]:
        text, version = self.read()
        doc = yaml.safe_load(text) or {}
        rows: list[dict[str, Any]] = []

        def add(kind: str, where: list[Any], node: dict, scope: str) -> None:
            real, fake = str(node.get("real", "")), str(node.get("fake", ""))
            rows.append(
                {
                    "kind": kind,
                    "path": where,
                    "scope": scope,
                    "real": real,
                    "fake": fake,
                    "warnings": name_warnings(real, fake),
                }
            )

        for i, env in enumerate(doc.get("env") or []):
            add("env", ["env", i], env, "env")
        for i, schema in enumerate(doc.get("schemas") or []):
            add("schema", ["schemas", i], schema, "schemas")
            for j, table in enumerate(schema.get("tables") or []):
                add("table", ["schemas", i, "tables", j], table, f"{schema.get('real')}")
                for k, column in enumerate(table.get("columns") or []):
                    where = ["schemas", i, "tables", j, "columns", k]
                    add("column", where, column, f"{schema.get('real')}.{table.get('real')}")
        for real, fake in (doc.get("functions") or {}).items():
            rows.append(
                {
                    "kind": "function",
                    "path": ["functions", real],
                    "scope": "functions",
                    "real": real,
                    "fake": fake,
                    "warnings": name_warnings(real, str(fake)),
                }
            )
        return {"version": version, "rows": rows, "generic": sorted(GENERIC)}

    def rename(self, changes: list[dict[str, Any]], version: str) -> int:
        """Apply `[{path, fake}]`, validate the whole mapping, then replace the file atomically."""

        def change(doc: Any) -> None:
            for item in changes:
                path, fake = item.get("path"), item.get("fake")
                if not isinstance(path, list) or not path or not isinstance(fake, str):
                    raise ConfigError(f"invalid change {item!r}")
                node = doc
                try:
                    for step in path[:-1] if path[0] == "functions" else path:
                        node = node[step]
                except (KeyError, IndexError, TypeError) as e:
                    raise ConfigError(f"no mapping entry at {path!r}") from e
                if path[0] == "functions":
                    if path[-1] not in node:
                        raise ConfigError(f"no mapping entry at {path!r}")
                    node[path[-1]] = fake
                elif isinstance(node, dict) and "fake" in node:
                    node["fake"] = fake
                else:
                    raise ConfigError(f"no mapping entry at {path!r}")

        self._edit(version, change)
        return len(changes)

    # ---- settings ------------------------------------------------------------------------------
    def settings(self) -> dict[str, Any]:
        text, version = self.read()
        config = ShadowConfig.model_validate(yaml.safe_load(text))
        return {
            "version": version,
            "seed": config.seed,
            "dialects": sorted({*DIALECTS, config.real_dialect}),
            "values": {
                "real_dialect": config.real_dialect,
                "mask_numbers": config.mask_numbers,
                "real_env_file": config.real_env_file or "",
                "queries": config.queries,
                "safe_identifiers": config.safe_identifiers,
                "safe_literals": config.safe_literals,
                "allow_terms": config.allow_terms,
                "agent.markers": config.agent.markers,
                "agent.hosts": config.agent.hosts,
                "agent.env": config.agent.env,
            },
        }

    def save_settings(self, values: dict[str, Any], version: str) -> None:
        known = {"real_dialect", "mask_numbers", "real_env_file", "agent.env", *LISTS}
        if unknown := set(values) - known:
            raise ConfigError(f"unknown setting(s): {', '.join(sorted(unknown))}")
        defaults = {"real_dialect": "postgres", "mask_numbers": True}

        def change(doc: Any) -> None:
            for key, value in values.items():
                if key in LISTS and not (
                    isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
                ):
                    raise ConfigError(f"{key} must be a list of non-empty texts")
                if key == "agent.env" and not (
                    isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
                ):
                    raise ConfigError("agent.env must map names to texts")
                parent, name = doc, key
                if key.startswith("agent."):
                    name = key.split(".", 1)[1]
                    if "agent" not in doc:
                        if _empty(value):
                            continue
                        doc["agent"] = CommentedMap()
                    parent = doc["agent"]
                if _empty(value) or (name not in parent and defaults.get(key) == value):
                    parent.pop(name, None)
                else:
                    parent[name] = value
            if "agent" in doc and not doc["agent"]:
                del doc["agent"]

        self._edit(version, change)


def _message(error: Any) -> str:
    where = ".".join(str(p) for p in error.get("loc", ()))
    return f"{where}: {error['msg']}" if where else str(error["msg"])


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
    }


def _time(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")


class Gui:
    """Each request loads the mapping again: it may change while the page is open."""

    def __init__(self, mapping: Path, workspace: Path, token: str | None = None) -> None:
        self.mapping_path = mapping.resolve()
        self.workspace = workspace.resolve()
        self.mapping = MappingFile(self.mapping_path)
        self.token = token or secrets.token_urlsafe(24)
        self.lock = threading.Lock()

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
        return {
            "version": __version__,
            "mapping": {
                "path": str(self.mapping_path),
                "modified_at": _time(self.mapping_path),
                "dialect": config.real_dialect,
                "schemas": len(config.schemas),
                "tables": len(config.tables),
                "columns": sum(len(t.columns) for _, t in config.tables.values()),
                "env": len(config.env),
                "risky": sum(1 for r in names if r["warnings"]),
                "queries": len(ctx.query_paths()),
            },
            "fake_tables": sorted(t.fake for _, t in config.tables.values()),
            "workspace": workspace,
            "guard": guard_warnings(ctx.guard()),
        }

    def review(self) -> list[dict[str, Any]]:
        return [_item(i, self.workspace) for i in self.context().review(self.workspace)]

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

    def save_settings(self, values: dict[str, Any], version: str) -> dict[str, Any]:
        with self.lock:
            self.mapping.save_settings(values, version)
        return {"saved": True}

    def server(self, port: int = 0) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", port), _handler(self))
        server.daemon_threads = True
        return server


PAGE = resources.files("shadowmap").joinpath("gui.html")


def _handler(gui: Gui) -> type[BaseHTTPRequestHandler]:
    def body_of(data: dict[str, Any]) -> Callable[[], Any]:
        routes: dict[str, Callable[[], Any]] = {
            "/api/apply": lambda: {"written": gui.apply([str(n) for n in data.get("names", [])])},
            "/api/generate": lambda: gui.generate(data.get("table"), int(data.get("depth", 1))),
            "/api/coverage": gui.coverage,
            "/api/mapping": lambda: gui.rename(list(data.get("changes", [])), str(data.get("version", ""))),
            "/api/settings": lambda: gui.save_settings(
                dict(data.get("values", {})), str(data.get("version", ""))
            ),
        }
        return routes  # type: ignore[return-value]

    get_routes: dict[str, Callable[[], Any]] = {
        "/api/status": gui.status,
        "/api/review": gui.review,
        "/api/mapping": gui.mapping.rows,
        "/api/settings": gui.mapping.settings,
    }

    class Handler(BaseHTTPRequestHandler):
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
            return f"shadowmap-{self.server.server_address[1]}"

        def _allowed(self, page: bool = False) -> bool:
            """The API needs the token in a header: a cross-site request cannot set one.

            The page also accepts it in the URL (first visit) or in the cookie set then (reloads).
            """
            port = self.server.server_address[1]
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
            if not any(secrets.compare_digest(g.encode(), gui.token.encode()) for g in given):
                self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
                return False
            return True

        def _run(self, action: Callable[[], Any]) -> None:
            try:
                self._json(HTTPStatus.OK, action())
            except Conflict as e:
                self._json(HTTPStatus.CONFLICT, {"error": str(e)})
            except (ShadowmapError, OSError, ValueError, TypeError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

        def do_GET(self) -> None:  # noqa: N802
            url = urlsplit(self.path)
            route = url.path
            if not self._allowed(page=route == "/"):
                return
            if route == "/" and url.query:
                # First visit: keep the token in a cookie and out of the address bar and history.
                self.send_response(HTTPStatus.SEE_OTHER)
                self.send_header(
                    "Set-Cookie", f"{self._cookie()}={gui.token}; HttpOnly; SameSite=Strict; Path=/"
                )
                self.send_header("Location", "/")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif route == "/":
                nonce = secrets.token_urlsafe(16)
                page = PAGE.read_text(encoding="utf-8")
                page = page.replace("{nonce}", nonce).replace("{token}", json.dumps(gui.token))
                self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8", nonce)
            elif route in get_routes:
                self._run(get_routes[route])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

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
            routes = body_of(data)
            route = urlsplit(self.path).path
            if route in routes:
                self._run(routes[route])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler
