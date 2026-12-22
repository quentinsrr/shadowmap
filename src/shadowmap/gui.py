"""Local web interface for the real side: review the agent's work and rename the mapping.

It shows real names, so it runs only on the user's machine:
- it listens on 127.0.0.1;
- every request needs a random token, so another website open in the browser cannot call it;
- the Host header must name the loopback address, which blocks DNS rebinding;
- everything the agent wrote is shown as text, never as HTML.
"""

from __future__ import annotations

import io
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import yaml
from pydantic import ValidationError
from ruamel.yaml import YAML

from .config import ShadowConfig
from .errors import ConfigError, ShadowmapError
from .review import FileReview, mark_applied

MAX_BODY = 1 << 20
TOKEN_HEADER = "X-Shadowmap-Token"


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if len(t) >= 3}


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


class MappingFile:
    """The mapping file, edited in place so that comments and layout survive."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.yaml = YAML()
        self.yaml.preserve_quotes = True
        self.yaml.width = 4096

    def _load(self) -> Any:
        return self.yaml.load(self.path.read_text(encoding="utf-8"))

    def rows(self) -> list[dict[str, Any]]:
        doc = self._load()
        rows: list[dict[str, Any]] = []

        def add(kind: str, where: list[Any], node: Any, label: str) -> None:
            real, fake = str(node.get("real", "")), str(node.get("fake", ""))
            rows.append(
                {
                    "kind": kind,
                    "path": where,
                    "label": label,
                    "real": real,
                    "fake": fake,
                    "warnings": name_warnings(real, fake),
                }
            )

        for i, env in enumerate(doc.get("env") or []):
            add("env", ["env", i], env, "")
        for i, schema in enumerate(doc.get("schemas") or []):
            add("schema", ["schemas", i], schema, "")
            for j, table in enumerate(schema.get("tables") or []):
                add("table", ["schemas", i, "tables", j], table, f"{schema['real']}")
                for k, column in enumerate(table.get("columns") or []):
                    where = ["schemas", i, "tables", j, "columns", k]
                    add("column", where, column, f"{schema['real']}.{table['real']}")
        return rows

    def rename(self, changes: list[dict[str, Any]]) -> None:
        """Apply `[{path, fake}]`, validate the whole mapping, then replace the file atomically."""
        doc = self._load()
        for change in changes:
            node = doc
            try:
                for step in change["path"]:
                    node = node[step]
                fake = change["fake"]
            except (KeyError, IndexError, TypeError) as e:
                raise ConfigError(f"no mapping entry at {change.get('path')!r}") from e
            if not isinstance(fake, str) or "fake" not in node:
                raise ConfigError(f"invalid change at {change['path']!r}")
            node["fake"] = fake
        buffer = io.StringIO()
        self.yaml.dump(doc, buffer)
        text = buffer.getvalue()
        try:
            ShadowConfig.model_validate(yaml.safe_load(text))
        except ValidationError as e:
            raise ConfigError("; ".join(err["msg"] for err in e.errors())) from e
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".shadowmap-", suffix=".yaml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, self.path.stat().st_mode & 0o777)
        os.replace(tmp, self.path)


def _item(item: FileReview) -> dict[str, Any]:
    return {
        "name": item.name,
        "status": item.status,
        "target": str(item.target) if item.target else "",
        "report": item.report.to_text() if item.report else "",
        "ok": bool(item.report and item.report.ok),
        "error": item.error,
        "real_sql": item.real_sql,
        "diff": item.diff,
        "applicable": item.applicable and bool(item.diff),
    }


class Gui:
    """`items` runs a fresh review: the workspace may change while the page is open."""

    def __init__(
        self,
        mapping: Path,
        workspace: Path,
        private_dir: Path,
        items: Callable[[], list[FileReview]],
        token: str | None = None,
    ) -> None:
        self.mapping = MappingFile(mapping)
        self.workspace = workspace
        self.private_dir = private_dir
        self.items = items
        self.token = token or secrets.token_urlsafe(24)

    def review(self) -> list[dict[str, Any]]:
        return [_item(i) for i in self.items() if i.status != "unchanged"]

    def apply(self, name: str) -> str:
        item = next((i for i in self.items() if i.name == name), None)
        if item is None or not item.applicable or not item.diff or item.target is None:
            raise ConfigError(f"{name} cannot be applied: review it again")
        item.target.parent.mkdir(parents=True, exist_ok=True)
        item.target.write_text(item.real_sql, encoding="utf-8")
        mark_applied(self.private_dir, self.workspace, item)
        return str(item.target)

    def server(self, port: int = 0) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", port), _handler(self))
        server.daemon_threads = True
        return server


def _handler(gui: Gui) -> type[BaseHTTPRequestHandler]:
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
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def _allowed(self) -> bool:
            port = self.server.server_address[1]
            if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                self._json(HTTPStatus.FORBIDDEN, {"error": "unexpected Host header"})
                return False
            query = parse_qs(urlsplit(self.path).query)
            given = self.headers.get(TOKEN_HEADER) or (query.get("t") or [""])[0]
            if not secrets.compare_digest(given.encode(), gui.token.encode()):
                self._json(HTTPStatus.FORBIDDEN, {"error": "missing or wrong token"})
                return False
            return True

        def _run(self, action: Callable[[], Any]) -> None:
            try:
                self._json(HTTPStatus.OK, action())
            except (ShadowmapError, OSError, ValueError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})

        def do_GET(self) -> None:  # noqa: N802
            if not self._allowed():
                return
            route = urlsplit(self.path).path
            if route == "/":
                nonce = secrets.token_urlsafe(16)
                page = PAGE.replace("{nonce}", nonce).replace("{token}", json.dumps(gui.token))
                self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8", nonce)
            elif route == "/api/review":
                self._run(gui.review)
            elif route == "/api/mapping":
                self._run(gui.mapping.rows)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._allowed():
                return
            if self.headers.get("Content-Type") != "application/json":
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSON only"})
                return
            size = int(self.headers.get("Content-Length") or 0)
            if size > MAX_BODY:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "request too large"})
                return
            try:
                body = json.loads(self.rfile.read(size) or b"{}")
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
                return
            route = urlsplit(self.path).path
            if route == "/api/apply":
                self._run(lambda: {"written": gui.apply(str(body.get("name", "")))})
            elif route == "/api/mapping":
                self._run(lambda: (gui.mapping.rename(list(body.get("changes", []))), {"saved": True})[1])
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return Handler


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>shadowmap</title>
<style nonce="{nonce}">
  :root { color-scheme: light dark; --line: #8884; --bad: #c0392b; --good: #1e8449; --warn: #b9770e; }
  body { font: 14px/1.45 system-ui, sans-serif; margin: 0; }
  header { display: flex; gap: 1rem; align-items: center; padding: .6rem 1rem; border-bottom: 1px solid var(--line); }
  header h1 { font-size: 1rem; margin: 0 1rem 0 0; }
  nav button { font: inherit; padding: .3rem .8rem; border: 1px solid var(--line); background: none;
               border-radius: 4px; cursor: pointer; color: inherit; }
  nav button[aria-pressed=true] { background: #8882; font-weight: 600; }
  main { padding: 1rem; max-width: 1200px; }
  .file { border: 1px solid var(--line); border-radius: 6px; margin-bottom: 1rem; }
  .file > h2 { font-size: .95rem; margin: 0; padding: .5rem .8rem; border-bottom: 1px solid var(--line);
               display: flex; gap: .8rem; align-items: center; }
  .file > div { padding: .5rem .8rem; }
  pre { margin: .3rem 0; padding: .5rem; overflow: auto; background: #8881; border-radius: 4px; font-size: 12.5px; }
  .add { color: var(--good); } .del { color: var(--bad); }
  .tag { font-size: .75rem; padding: 0 .4rem; border-radius: 3px; border: 1px solid currentColor; }
  .ok { color: var(--good); } .ko { color: var(--bad); } .warn { color: var(--warn); }
  table { border-collapse: collapse; width: 100%; }
  th, td { text-align: left; padding: .25rem .5rem; border-bottom: 1px solid var(--line); vertical-align: top; }
  td input { font: 12.5px ui-monospace, monospace; width: 100%; box-sizing: border-box; }
  td.real { font-family: ui-monospace, monospace; font-size: 12.5px; }
  .bar { display: flex; gap: 1rem; align-items: center; margin-bottom: .8rem; }
  #msg { margin-left: auto; }
  button.primary { font: inherit; padding: .3rem .9rem; cursor: pointer; }
</style>
</head>
<body>
<header>
  <h1>shadowmap</h1>
  <nav><button id="tab-review" aria-pressed="true">Review</button>
       <button id="tab-mapping" aria-pressed="false">Mapping</button></nav>
  <span id="msg" role="status"></span>
</header>
<main id="main"></main>
<script nonce="{nonce}">
"use strict";
const TOKEN = {token};
const main = document.getElementById("main"), msg = document.getElementById("msg");

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v; else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return node;
}
function say(text, cls = "") { msg.textContent = text; msg.className = cls; }
async function call(path, body) {
  const options = { headers: { "X-Shadowmap-Token": TOKEN } };
  if (body !== undefined) {
    options.method = "POST"; options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options), data = await response.json();
  if (!response.ok) throw new Error(data.error || response.statusText);
  return data;
}
function diffBlock(text) {
  const pre = el("pre");
  for (const line of text.split("\\n")) {
    const cls = line.startsWith("+") && !line.startsWith("+++") ? "add"
              : line.startsWith("-") && !line.startsWith("---") ? "del" : "";
    pre.append(el("span", cls ? { class: cls } : {}, line + "\\n"));
  }
  return pre;
}

async function showReview() {
  say("reviewing…");
  let items;
  try { items = await call("/api/review"); } catch (e) { say(e.message, "ko"); return; }
  main.replaceChildren();
  say(items.length ? `${items.length} changed file(s)` : "no change since the workspace was generated");
  for (const item of items) {
    const head = el("h2", {}, el("span", { class: "tag" }, item.status), item.name);
    if (item.target) head.append(el("span", {}, "→ " + item.target));
    const body = el("div");
    if (item.status === "deleted") body.append("Deleted by the agent: the real file is left untouched.");
    else {
      head.append(el("span", { class: item.ok ? "ok" : "ko" }, item.ok ? "checks passed" : "checks failed"));
      body.append(el("pre", {}, item.report));
      if (item.error) body.append(el("p", { class: "ko" }, "Translation refused: " + item.error));
      if (item.diff) body.append(diffBlock(item.diff));
      else if (item.real_sql) body.append(el("p", {}, "No difference with the real file."));
      if (item.applicable) {
        const button = el("button", { class: "primary", onclick: async () => {
          if (!confirm(`Write ${item.target}?`)) return;
          button.disabled = true;
          try { const r = await call("/api/apply", { name: item.name }); say("written: " + r.written, "ok"); showReview(); }
          catch (e) { say(e.message, "ko"); button.disabled = false; }
        } }, "Apply to the real project");
        body.append(button);
      }
    }
    main.append(el("section", { class: "file" }, head, body));
  }
}

async function showMapping() {
  say("loading…");
  let rows;
  try { rows = await call("/api/mapping"); } catch (e) { say(e.message, "ko"); return; }
  const inputs = [];
  const tbody = el("tbody");
  for (const row of rows) {
    const input = el("input", { value: row.fake, spellcheck: "false", "aria-label": "fake name of " + row.real });
    const notes = el("td", { class: "warn" }, row.warnings.join("; "));
    input.addEventListener("input", () => { input.dataset.changed = input.value !== row.fake ? "1" : ""; });
    inputs.push([row, input]);
    tbody.append(el("tr", {}, el("td", {}, row.kind), el("td", { class: "real" }, row.label ? row.label + "." : "", row.real),
                    el("td", {}, input), notes));
  }
  const risky = rows.filter(r => r.warnings.length).length;
  const save = el("button", { class: "primary", onclick: async () => {
    const changes = inputs.filter(([, i]) => i.dataset.changed).map(([r, i]) => ({ path: r.path, fake: i.value.trim() }));
    if (!changes.length) { say("nothing to save"); return; }
    try { await call("/api/mapping", { changes }); say(`saved ${changes.length} name(s): run generate --force again`, "ok"); showMapping(); }
    catch (e) { say(e.message, "ko"); }
  } }, "Save");
  main.replaceChildren(
    el("div", { class: "bar" }, save, el("span", { class: risky ? "warn" : "ok" },
       risky ? `${risky} fake name(s) may reveal the real one` : "no fake name repeats a real one")),
    el("table", {}, el("thead", {}, el("tr", {}, el("th", {}, "kind"), el("th", {}, "real"),
       el("th", {}, "fake"), el("th", {}, "warning"))), tbody));
  say("");
}

const tabs = { review: showReview, mapping: showMapping };
for (const [name, show] of Object.entries(tabs)) {
  document.getElementById("tab-" + name).addEventListener("click", () => {
    for (const other of Object.keys(tabs))
      document.getElementById("tab-" + other).setAttribute("aria-pressed", String(other === name));
    show();
  });
}
history.replaceState(null, "", "/");  // keep the token out of the address bar and history
showReview();
</script>
</body>
</html>
"""
