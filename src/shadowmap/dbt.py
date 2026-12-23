"""dbt models: SQL with `{{ ref() }}`, `{{ source() }}` and `{{ config() }}`.

The template is turned into plain SQL before translation: a source becomes its table, a ref becomes a
CTE stub with the output columns of the model it points to (read from that model's own SQL). After
translation the stubs are removed and the calls are written back with fake names. Any other Jinja
(blocks, variables, macros, `this`) is refused rather than guessed.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb
from sqlglot import exp

from .errors import UnknownIdentifierError, UnsupportedSQLError
from .resolver import Out, Resolver, Statement

if TYPE_CHECKING:
    from .rewriter import Rewriter, Side

TAG = re.compile(r"\{\{-?(.*?)-?\}\}|\{%-?(.*?)-?%\}|\{#.*?#\}", re.S)
REF = "__dbt_ref_{}__"
SRC = "__dbt_src_{}__"
PLACEHOLDER = re.compile(r"__dbt_(ref|src)_(\d+)__")
VIEWS = "dbt_models"
CONFIG_VALUES = {
    "materialized": {"table", "view", "incremental", "ephemeral"},
    "incremental_strategy": {"merge", "append", "delete+insert", "insert_overwrite", "microbatch"},
    "on_schema_change": {"ignore", "fail", "append_new_columns", "sync_all_columns"},
}


def is_template(text: str) -> bool:
    return "{{" in text or "{%" in text or "{#" in text


@dataclass
class Template:
    configs: list[dict[str, Any]] = field(default_factory=list)
    sql: str = ""
    refs: list[str] = field(default_factory=list)  # model names, by placeholder index
    sources: list[tuple[str, str]] = field(default_factory=list)


def _call(text: str) -> tuple[str, list[Any], dict[str, Any]]:
    try:
        node = ast.parse(text.strip(), mode="eval").body
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            raise ValueError
        args = [ast.literal_eval(a) for a in node.args]
        kwargs = {k.arg: ast.literal_eval(k.value) for k in node.keywords if k.arg}
        if len(kwargs) != len(node.keywords):
            raise ValueError
    except (SyntaxError, ValueError):
        raise UnsupportedSQLError(
            "only ref(), source() and config() with literal arguments are supported"
        ) from None
    return node.func.id, args, kwargs


def parse(text: str) -> Template:
    out = Template()
    parts: list[str] = []
    position, started = 0, False
    for match in TAG.finditer(text):
        before = text[position : match.start()]
        position = match.end()
        if match.group(2) is not None:
            raise UnsupportedSQLError(
                "Jinja blocks ({% ... %}) are not supported, only ref, source and config"
            )
        parts.append(before)
        if before.strip():
            started = True
        if match.group(1) is None:  # a comment: free text never crosses
            continue
        name, args, kwargs = _call(match.group(1))
        if name == "config":
            if started or args:
                raise UnsupportedSQLError("config() goes before the SQL, with keyword arguments")
            out.configs.append(kwargs)
        elif name == "ref":
            if len(args) != 1 or kwargs or not isinstance(args[0], str):
                raise UnsupportedSQLError("ref() takes one model name")
            if args[0] not in out.refs:
                out.refs.append(args[0])
            parts.append(REF.format(out.refs.index(args[0])))
            started = True
        elif name == "source":
            if len(args) != 2 or kwargs or not all(isinstance(a, str) for a in args):
                raise UnsupportedSQLError("source() takes a source name and a table name")
            pair = (args[0], args[1])
            if pair not in out.sources:
                out.sources.append(pair)
            parts.append(SRC.format(out.sources.index(pair)))
            started = True
        else:
            raise UnsupportedSQLError("only ref(), source() and config() are supported in dbt models")
    parts.append(text[position:])
    out.sql = "".join(parts)
    return out


class Models:
    """Output columns of the dbt models of a project, read from their real SQL."""

    def __init__(self, rewriter: Rewriter) -> None:
        self.rewriter = rewriter
        self.cache: dict[str, list[Out]] = {}
        self.active: set[str] = set()

    def real_name(self, name: str, side: Side) -> str:
        models = self.rewriter.models()
        if side == "fake":
            real = self.rewriter.store.aliases.get(name.lower())
            if real is None or real not in models:
                raise UnknownIdentifierError(f"ref to an unknown model {name!r}")
            return real
        if name not in models:
            raise UnknownIdentifierError("ref to an unknown model")
        return name

    def outputs(self, real: str) -> list[Out]:
        if real not in self.cache:
            if real in self.active:
                raise UnsupportedSQLError("dbt models reference each other in a cycle")
            self.active.add(real)
            try:
                tree = stubbed(self.rewriter, parse(self.rewriter.models()[real]), "real", self)
                statement = Resolver(self.rewriter.config, "forward", self.rewriter._scratch()).run(tree)
            finally:
                self.active.discard(real)
            if any(not o.src for o in statement.outputs):
                raise UnsupportedSQLError("a referenced model has an unnamed output column")
            self.cache[real] = statement.outputs
        return self.cache[real]


def _with(tree: exp.Expression) -> exp.With | None:
    return tree.args.get("with_")


def stubbed(rewriter: Rewriter, template: Template, side: Side, models: Models) -> exp.Expression:
    """The SQL of a template, refs as CTE stubs and sources as tables, on one side."""
    sql = template.sql
    for i, (source, table) in enumerate(template.sources):
        sql = sql.replace(SRC.format(i), f"{source}.{table}")
    trees = rewriter.parse(sql, side)
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise UnsupportedSQLError("a dbt model is one query")
    tree = trees[0]
    stubs = []
    for i, name in enumerate(template.refs):
        outs = models.outputs(models.real_name(name, side))
        columns = ", ".join(f"NULL AS {_quote(o.src if side == 'real' else o.dst)}" for o in outs)
        stubs.append(rewriter.parse(f"WITH {REF.format(i)} AS (SELECT {columns}) SELECT 1", side)[0])
    if stubs:
        ctes = [s.args["with_"].expressions[0] for s in stubs]
        existing = _with(tree)
        if existing is None:
            tree.set("with_", exp.With(expressions=ctes))
        else:
            if existing.args.get("recursive"):
                raise UnsupportedSQLError("recursive CTEs are not supported in dbt models")
            existing.set("expressions", ctes + list(existing.expressions))
    return tree


def _quote(name: str) -> str:
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else '"' + name.replace('"', '""') + '"'


def _unstub(
    rewriter: Rewriter, text: str, side: Side, columns: list[list[str]], sources: list[tuple[str, str]]
) -> exp.Expression:
    """Remove the stubs (the first CTEs) and put placeholders where they and the sources are used.

    `columns` holds the names each stub must expose: a stub alias may have been given a pseudonym where the
    model itself keeps its column name, so references to it are renamed to the model's own names.
    """
    tree = rewriter.parse(text, side)[0]
    names: list[str] = []
    if columns:
        existing = _with(tree)
        stubs, rest = existing.expressions[: len(columns)], existing.expressions[len(columns) :]
        names = [s.alias_or_name.lower() for s in stubs]
        renames: dict[str, str] = {}
        for stub, wanted_names in zip(stubs, columns, strict=True):
            got = [p.alias_or_name for p in stub.this.expressions]
            for have, want in zip(got, wanted_names, strict=True):
                if have.lower() != want.lower():
                    if renames.setdefault(have.lower(), want) != want:
                        raise UnsupportedSQLError("two referenced models expose clashing column names")
        if rest:
            existing.set("expressions", rest)
        else:
            tree.set("with_", None)
        for ident in list(tree.find_all(exp.Identifier)):
            if ident.name.lower() in renames:
                ident.set("this", renames[ident.name.lower()])
    wanted = {(s.lower(), t.lower()): i for i, (s, t) in enumerate(sources)}
    for table in list(tree.find_all(exp.Table)):
        db = table.args.get("db")
        if not db and table.name.lower() in names:
            table.set("this", exp.to_identifier(REF.format(names.index(table.name.lower()))))
        elif db and (db.name.lower(), table.name.lower()) in wanted:
            table.set("db", None)
            table.set("this", exp.to_identifier(SRC.format(wanted[(db.name.lower(), table.name.lower())])))
    return tree


def _source_names(rewriter: Rewriter, sources: list[tuple[str, str]], forward: bool) -> list[tuple[str, str]]:
    out = []
    for schema, table in sources:
        key = next(
            (k for k, (s, t) in rewriter.config.tables.items()
             if (s.real if forward else s.fake).lower() == schema.lower()
             and (t.real if forward else t.fake).lower() == table.lower()),
            None,
        )  # fmt: skip
        if key is None:
            detail = "" if forward else f" ({schema!r}, {table!r})"
            raise UnknownIdentifierError(f"source(){detail} names a table that is not in the mapping")
        s, t = rewriter.config.tables[key]
        out.append((s.fake, t.fake) if forward else (s.real, t.real))
    return out


def _config(configs: list[dict[str, Any]], outputs: dict[str, str]) -> str:
    """`outputs` maps the model's output column names to their translation (for unique_key)."""
    lines = []
    for config in configs:
        parts = []
        for key, value in config.items():
            if key in CONFIG_VALUES:
                if value not in CONFIG_VALUES[key]:
                    raise UnsupportedSQLError(f"config {key} has an unsupported value")
            elif key == "unique_key":
                keys = [value] if isinstance(value, str) else value
                if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                    raise UnsupportedSQLError("unique_key is a column name or a list of them")
                if not all(k.lower() in outputs for k in keys):
                    raise UnsupportedSQLError("unique_key names a column the model does not return")
                done = [outputs[k.lower()] for k in keys]
                value = done[0] if isinstance(value, str) else done
            else:
                raise UnsupportedSQLError(f"config {key} is not supported")
            parts.append(f"{key}={value!r}")
        lines.append("{{ config(" + ", ".join(parts) + ") }}")
    return "\n".join(lines) + ("\n\n" if lines else "")


def _render(
    rewriter: Rewriter, tree: exp.Expression, side: Side, refs: list[str], sources: list[tuple[str, str]]
) -> str:
    text = rewriter._render(tree, side)

    def put(match: re.Match[str]) -> str:
        i = int(match.group(2))
        if match.group(1) == "ref":
            return f"{{{{ ref('{refs[i]}') }}}}"
        return f"{{{{ source('{sources[i][0]}', '{sources[i][1]}') }}}}"

    return PLACEHOLDER.sub(put, text)


def forward(rewriter: Rewriter, text: str) -> str:
    template = parse(text)
    models = Models(rewriter)
    tree = stubbed(rewriter, template, "real", models)
    before = [p.alias_or_name for p in tree.selects]
    fake_sql = rewriter._forward_one(tree)
    fake_refs = [rewriter.file_name(m) for m in template.refs]
    fake_sources = _source_names(rewriter, template.sources, True)
    columns = [[o.dst for o in models.outputs(m)] for m in template.refs]
    out_tree = _unstub(rewriter, fake_sql, "fake", columns, fake_sources)
    outputs = dict(
        zip((b.lower() for b in before), (p.alias_or_name for p in out_tree.selects), strict=False)
    )
    out = _config(template.configs, outputs) + _render(rewriter, out_tree, "fake", fake_refs, fake_sources)
    out = out.rstrip() + "\n"
    # The template layer is checked too: back to real names, it must give the canonical original.
    if reverse(rewriter.scratch(), out) != normalize(rewriter, text):
        raise UnsupportedSQLError("the dbt model does not survive the round trip")
    rewriter._guard.enforce(rewriter._guard.scan_text(out, "rewritten model"))
    return out


def reverse(rewriter: Rewriter, text: str) -> str:
    template = parse(text)
    models = Models(rewriter)
    real_refs = [models.real_name(m, "fake") for m in template.refs]
    tree = stubbed(rewriter, template, "fake", models)
    before = [p.alias_or_name for p in tree.selects]
    real_sql = rewriter._reverse_one(tree)
    real_sources = _source_names(rewriter, template.sources, False)
    columns = [[o.src for o in models.outputs(m)] for m in real_refs]
    out_tree = _unstub(rewriter, real_sql, "real", columns, real_sources)
    outputs = dict(
        zip((b.lower() for b in before), (p.alias_or_name for p in out_tree.selects), strict=False)
    )
    out = _config(template.configs, outputs) + _render(rewriter, out_tree, "real", real_refs, real_sources)
    return out.rstrip() + "\n"


def normalize(rewriter: Rewriter, text: str, side: Side = "real") -> str:
    template = parse(text)
    sql = template.sql
    for i, (source, table) in enumerate(template.sources):
        sql = sql.replace(SRC.format(i), f"{source}.{table}")
    tree = _unstub(rewriter, rewriter._render(rewriter.parse(sql, side)[0], side), side, [], template.sources)
    configs = "\n".join(
        "{{ config(" + ", ".join(f"{k}={v!r}" for k, v in c.items()) + ") }}" for c in template.configs
    )
    configs += "\n\n" if configs else ""
    return (configs + _render(rewriter, tree, side, template.refs, template.sources)).rstrip() + "\n"


def analyze(rewriter: Rewriter, text: str, side: Side) -> list[Statement]:
    tree = stubbed(rewriter, parse(text), side, Models(rewriter))
    direction = "forward" if side == "real" else "reverse"
    return [Resolver(rewriter.config, direction, rewriter._scratch()).run(tree)]


def executable(text: str) -> str:
    """Mock SQL of a fake model, for DuckDB: refs read the model views, sources their tables."""
    template = parse(text)
    sql = template.sql
    for i, name in enumerate(template.refs):
        sql = sql.replace(REF.format(i), f'{VIEWS}."{name}"')
    for i, (source, table) in enumerate(template.sources):
        sql = sql.replace(SRC.format(i), f"{source}.{table}")
    return sql


def create_model_views(database: Path, models: dict[str, str]) -> list[str]:
    """Create `dbt_models.<model>` views in the mock database, upstream first. Returns the models left out."""
    pending = dict(models)
    with duckdb.connect(str(database)) as con:
        con.execute(f"CREATE SCHEMA IF NOT EXISTS {VIEWS}")
        progress = True
        while pending and progress:
            progress = False
            for name, text in list(pending.items()):
                try:
                    con.execute(f'CREATE VIEW {VIEWS}."{name}" AS {executable(text)}')
                except duckdb.Error:
                    continue
                del pending[name]
                progress = True
    return sorted(pending)
