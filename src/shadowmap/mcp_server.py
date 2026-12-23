"""Minimal MCP server: JSON-RPC 2.0, one message per line on stdio, tools only.

Only agent-safe tools are exposed. Translation to the real side is deliberately absent, and every
answer goes through the leak guard.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import IO, Any

import duckdb

from . import __version__, dbt
from .config import ShadowConfig
from .contracts import check_query
from .env_guard import LeakGuard
from .errors import LeakError, ShadowmapError
from .lineage import Lineage
from .rewriter import Rewriter
from .synth_db import open_sandbox
from .workspace import manifest

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_ROWS = 200


def _tool(name: str, description: str, required: list[str], **props: dict) -> dict:
    schema = {"type": "object", "properties": props, "required": required, "additionalProperties": False}
    return {"name": name, "description": description, "inputSchema": schema}


SQL = {"type": "string", "description": "One DuckDB statement"}
TOOLS = [
    _tool("describe_schema", "Tables, columns and keys of the mock database", []),
    _tool("run_query", f"Run a SELECT on the mock database (at most {MAX_ROWS} rows)", ["sql"], sql=SQL),
    _tool(
        "validate_query",
        "Check a statement against the contracts; writes are rolled back",
        ["sql"],
        sql=SQL,
        contract={"type": "string", "description": "Contract name"},
    ),
    _tool(
        "run_mongo",
        f"Run a MongoDB find or aggregate query on the mock collections (at most {MAX_ROWS} documents)",
        ["query"],
        query={
            "type": "string",
            "description": 'JSON: {"collection": ..., "find": {...}} or {..., "aggregate": [...]}',
        },
    ),
    _tool(
        "slice",
        "Tables and lineage around a table or a column",
        ["ref"],
        ref={"type": "string", "description": "table, schema.table or schema.table.column"},
        depth={"type": "integer", "minimum": 0, "default": 1},
    ),
]


class McpServer:
    def __init__(
        self, config: ShadowConfig, database: Path, rewriter: Rewriter, lineage: Lineage, guard: LeakGuard
    ) -> None:
        self.config, self.database, self.rewriter = config, database, rewriter
        self.lineage, self.guard = lineage, guard

    def _call(self, name: str, args: dict[str, Any]) -> str:
        if name == "describe_schema":
            return json.dumps(manifest(self.config))
        if name == "slice":
            part = self.lineage.slice(str(args["ref"]), int(args.get("depth", 1)))
            return json.dumps(self.lineage.to_dict(part))
        if name == "validate_query":
            contract = self.config.contract(args["contract"]) if args.get("contract") else None
            with open_sandbox(self.database, self.config) as con:
                return check_query(con, self.config, args["sql"], contract, self.rewriter).to_text()
        if name == "run_mongo":
            from .mongo_eval import run_query as run_mongo

            text = args["query"] if isinstance(args["query"], str) else json.dumps(args["query"])
            statement = self.rewriter.using("mongodb").analyze(text, "fake")[0]
            if statement.target is not None or '"$out"' in text or '"$merge"' in text:
                raise ShadowmapError("run_mongo does not run queries that write")
            docs = run_mongo(self.database.parent, text)
            return json.dumps({"documents": docs[:MAX_ROWS], "truncated": len(docs) > MAX_ROWS}, default=str)
        if name == "run_query":
            # The resolver only accepts queries on declared tables.
            if len(found := self.rewriter.analyze(args["sql"], "fake")) != 1 or found[0].target:
                raise ShadowmapError("run_query accepts a single SELECT")
            with open_sandbox(self.database, self.config, read_only=True) as con:
                sql = dbt.executable(args["sql"]) if dbt.is_template(args["sql"]) else args["sql"]
                cursor = con.execute(sql)
                columns = [d[0] for d in cursor.description]
                rows = cursor.fetchmany(MAX_ROWS + 1)
            result = {"columns": columns, "rows": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS}
            return json.dumps(result, default=str)
        raise LookupError(name)

    def _tool_result(self, params: dict[str, Any]) -> dict:
        error = False
        try:
            text = self._call(params["name"], params.get("arguments") or {})
        except (ShadowmapError, duckdb.Error) as e:
            text, error = str(e), True
        try:
            self.guard.enforce(self.guard.scan_text(text))
        except LeakError:
            text, error = "answer blocked by the leak guard", True
        return {"content": [{"type": "text", "text": text}], "isError": error}

    def handle(self, message: Any) -> dict | None:
        """Answer one message; notifications return None."""
        if not isinstance(message, dict) or not isinstance(message.get("method"), str):
            return _error(None, -32600, "invalid request")
        if "id" not in message:
            return None
        ident, method = message["id"], message["method"]
        params = message.get("params") or {}
        try:
            if method == "initialize":
                asked = params.get("protocolVersion")
                result: dict = {
                    "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "shadowmap", "version": __version__},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = self._tool_result(params)
            else:
                return _error(ident, -32601, "method not found")
        except (LookupError, TypeError, ValueError, AttributeError):
            return _error(ident, -32602, "invalid params")
        except Exception:  # the server must survive, and the message could quote private data
            return _error(ident, -32603, "internal error")
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def serve(self, stdin: IO[str], stdout: IO[str]) -> None:
        for line in stdin:
            if not line.strip():
                continue
            try:
                answer = self.handle(json.loads(line))
            except json.JSONDecodeError:
                answer = _error(None, -32700, "parse error")
            if answer is not None:
                stdout.write(json.dumps(answer) + "\n")
                stdout.flush()


def _error(ident: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}
