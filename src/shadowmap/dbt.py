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

from .errors import ShadowmapError, UnknownIdentifierError, UnsupportedSQLError
from .resolver import Out, Resolver, Statement, _hint

if TYPE_CHECKING:
    from .rewriter import Rewriter, Side

TAG = re.compile(r"\{\{-?(.*?)-?\}\}|\{%-?(.*?)-?%\}|\{#.*?#\}", re.S)
REF = "__dbt_ref_{}__"
SRC = "__dbt_src_{}__"
THIS = "__dbt_this__"
MARK = "__dbt_incremental_filter__"
INCREMENTAL = "\x00incremental\x00"
PLACEHOLDER = re.compile(r"__dbt_(ref|src|this)_?(\d*)__")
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
    sql: str = ""  # with INCREMENTAL where the `{% if is_incremental() %}` block was
    refs: list[str] = field(default_factory=list)  # model names, by placeholder index
    sources: list[tuple[str, str]] = field(default_factory=list)
    incremental: str | None = None  # body of the block

    def variant(self, incremental: bool) -> str:
        return self.sql.replace(INCREMENTAL, (self.incremental or "") if incremental else "")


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
            "only ref(), source(), config(), this and is_incremental() blocks are supported"
        ) from None
    return node.func.id, args, kwargs


def parse(text: str) -> Template:
    out = Template()
    parts: list[str] = []
    block: list[str] | None = None  # parts of the is_incremental() block while inside it
    position, started = 0, False
    for match in TAG.finditer(text):
        before = text[position : match.start()]
        position = match.end()
        target = parts if block is None else block
        target.append(before)
        if before.strip():
            started = True
        if match.group(2) is not None:
            statement = " ".join(match.group(2).split())
            if statement == "if is_incremental()" and block is None and out.incremental is None:
                block = []
            elif statement == "endif" and block is not None:
                out.incremental = "".join(block)
                parts.append(INCREMENTAL)
                block = None
            else:
                raise UnsupportedSQLError(
                    "the only Jinja block supported is one {% if is_incremental() %} ... {% endif %}"
                )
            continue
        if match.group(1) is None:  # a comment: free text never crosses
            continue
        if match.group(1).strip() == "this":
            if block is None:
                raise UnsupportedSQLError("{{ this }} is only supported inside the is_incremental() block")
            block.append(THIS)
            continue
        name, args, kwargs = _call(match.group(1))
        if name == "config":
            if started or args or block is not None:
                raise UnsupportedSQLError("config() goes before the SQL, with keyword arguments")
            out.configs.append(kwargs)
            continue
        if name == "ref":
            if len(args) != 1 or kwargs or not isinstance(args[0], str):
                raise UnsupportedSQLError("ref() takes one model name")
            if args[0] not in out.refs:
                out.refs.append(args[0])
            target.append(REF.format(out.refs.index(args[0])))
        elif name == "source":
            if len(args) != 2 or kwargs or not all(isinstance(a, str) for a in args):
                raise UnsupportedSQLError("source() takes a source name and a table name")
            pair = (args[0], args[1])
            if pair not in out.sources:
                out.sources.append(pair)
            target.append(SRC.format(out.sources.index(pair)))
        else:
            raise UnsupportedSQLError("only ref(), source(), config() and this are supported in dbt models")
        started = True
    if block is not None:
        raise UnsupportedSQLError("{% if is_incremental() %} has no {% endif %}")
    parts.append(text[position:])
    out.sql = "".join(parts)
    if out.incremental is not None and not re.match(r"\s*(where|and)\b", out.incremental, re.I):
        raise UnsupportedSQLError("the is_incremental() block must add a filter: WHERE ... or AND ...")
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
                fakes = [f for f, r in self.rewriter.store.aliases.items() if r in models]
                raise UnknownIdentifierError(f"ref to an unknown model {name!r}" + _hint(name.lower(), fakes))
            return real
        if name not in models:
            # Real side: the close names offered are real model names, on the user's own screen.
            hint = _hint(name.lower(), list(models))
            raise UnknownIdentifierError(f"ref to an unknown model {name!r}{hint}")
        return name

    def outputs(self, real: str) -> list[Out]:
        if real not in self.cache:
            if real in self.active:
                raise UnsupportedSQLError("dbt models reference each other in a cycle")
            self.active.add(real)
            try:
                tree = stubbed(self.rewriter, parse(self.rewriter.models()[real]), "real", self)
                statement = Resolver(self.rewriter.config, "forward", self.rewriter._scratch()).run(tree)
            except ShadowmapError as e:
                if str(e).startswith(("dbt models reference each other", "a referenced model")):
                    raise  # names nothing
                # The model is real SQL: its error would quote real names, maybe to the agent.
                kind = type(e).__name__
                raise UnsupportedSQLError(f"a referenced model cannot be translated ({kind})") from None
            finally:
                self.active.discard(real)
            if any(not o.src for o in statement.outputs):
                raise UnsupportedSQLError("a referenced model has an unnamed output column")
            self.cache[real] = statement.outputs
        return self.cache[real]


def _with(tree: exp.Expr) -> exp.With | None:
    return tree.args.get("with_")


def _own_outputs(rewriter: Rewriter, template: Template, side: Side, models: Models) -> list[Out]:
    """Output columns of the model itself (full refresh), for `{{ this }}`."""
    tree = stubbed(rewriter, template, side, models)
    direction = "forward" if side == "real" else "reverse"
    outs = Resolver(rewriter.config, direction, rewriter._scratch()).run(tree).outputs
    if any(not o.src for o in outs):
        raise UnsupportedSQLError("an incremental model needs a name for every output column")
    return outs


def stubbed(
    rewriter: Rewriter,
    template: Template,
    side: Side,
    models: Models,
    incremental: bool = False,
    this: list[str] | None = None,
) -> exp.Expr:
    """The SQL of a template, refs (and `this`) as CTE stubs and sources as tables, on one side."""
    sql = template.variant(incremental)
    for i, (source, table) in enumerate(template.sources):
        if side == "real":
            source, table = resolve_source(rewriter, source, table)
        sql = sql.replace(SRC.format(i), f"{source}.{table}")
    trees = rewriter.parse(sql, side)
    if len(trees) != 1 or not isinstance(trees[0], exp.Query):
        raise UnsupportedSQLError("a dbt model is one query")
    tree = trees[0]
    stubs = []
    for i, name in enumerate(template.refs):
        outs = models.outputs(models.real_name(name, side))
        stubs.append((REF.format(i), [o.src if side == "real" else o.dst for o in outs]))
    if incremental:
        stubs.append((THIS, this or []))
    if stubs:
        ctes = []
        for name, columns in stubs:
            body = ", ".join(f"NULL AS {_quote(c)}" for c in columns)
            ctes.append(
                rewriter.parse(f"WITH {name} AS (SELECT {body}) SELECT 1", side)[0]
                .args["with_"]
                .expressions[0]
            )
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
    rewriter: Rewriter,
    text: str,
    side: Side,
    stubs: list[tuple[str, list[str]]],
    sources: list[tuple[str, str]],
) -> exp.Expr:
    """Remove the stubs (the first CTEs) and put placeholders where they and the sources are used.

    `stubs` gives each stub's placeholder and the names it must expose: a stub alias may have been given a
    pseudonym where the model keeps its column name, so references to it are renamed to the model's names.
    """
    tree = rewriter.parse(text, side)[0]
    names: dict[str, str] = {}
    if stubs:
        existing = _with(tree)
        assert existing is not None  # stubbed() always adds the stubs' WITH
        found, rest = existing.expressions[: len(stubs)], existing.expressions[len(stubs) :]
        renames: dict[str, str] = {}
        for stub, (placeholder, wanted_names) in zip(found, stubs, strict=True):
            names[stub.alias_or_name.lower()] = placeholder
            got = [p.alias_or_name for p in stub.this.expressions]
            for have, want in zip(got, wanted_names, strict=True):
                if have.lower() != want.lower() and renames.setdefault(have.lower(), want) != want:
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
            table.set("this", exp.to_identifier(names[table.name.lower()]))
        elif db and (db.name.lower(), table.name.lower()) in wanted:
            table.set("db", None)
            table.set("this", exp.to_identifier(SRC.format(wanted[(db.name.lower(), table.name.lower())])))
    return tree


def resolve_source(rewriter: Rewriter, source: str, table: str) -> tuple[str, str]:
    """Real schema and table behind `source(source, table)`: `dbt_sources`, else the source is the schema."""
    target = {k.lower(): v for k, v in rewriter.config.dbt_sources.items()}.get(f"{source}.{table}".lower())
    if target is None:
        return source, table
    schema, _, name = target.partition(".")
    return schema, name


def _source_names(
    rewriter: Rewriter, sources: list[tuple[str, str]], forward: bool
) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    """For each source of one side: the table it is on the other side, and the arguments to write."""
    back = {v.lower(): k for k, v in rewriter.config.dbt_sources.items()}
    out = []
    for schema, table in sources:
        if forward:
            schema, table = resolve_source(rewriter, schema, table)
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
        if forward:
            out.append(((s.fake, t.fake), (s.fake, t.fake)))
        else:
            written = back.get(f"{s.real}.{t.real}".lower())
            shown = tuple(written.split(".", 1)) if written else (s.real, t.real)
            out.append(((s.real, t.real), shown))
    return out


def _config(configs: list[dict[str, Any]], outputs: dict[str, str] | None) -> str:
    """`outputs` maps output columns to their translation (for unique_key); None keeps the values."""
    lines = []
    for config in configs:
        parts = []
        for key, value in config.items():
            if outputs is None:
                pass
            elif key in CONFIG_VALUES:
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


def _assemble(
    rewriter: Rewriter,
    side: Side,
    base: exp.Expr,
    incremental: exp.Expr | None,
    refs: list[str],
    sources: list[tuple[str, str]],
) -> str:
    """Render the model; the incremental variant must be the base one plus a filter, written as the block."""
    block = ""
    if incremental is not None:
        base_where, inc_where = base.args.get("where"), incremental.args.get("where")
        if inc_where is None:
            raise UnsupportedSQLError("the is_incremental() block must add a filter")
        if base_where is None:
            keyword, extra = "WHERE", inc_where.this
        elif isinstance(inc_where.this, exp.And) and inc_where.this.left == base_where.this:
            keyword, extra = "AND", inc_where.this.right
        else:
            raise UnsupportedSQLError("the is_incremental() block must add one filter to the WHERE clause")
        check = incremental.copy()
        check.set("where", base_where.copy() if base_where is not None else None)
        if check != base:
            raise UnsupportedSQLError("the is_incremental() block may only add a filter")
        base = base.copy()
        if base_where is None:
            base.set("where", exp.Where(this=exp.column(MARK)))
        else:
            base.args["where"].set("this", exp.And(this=base_where.this.copy(), expression=exp.column(MARK)))
        block = f"{{% if is_incremental() %}}\n{keyword} {rewriter._render(extra, side)}\n{{% endif %}}"
    text = rewriter._render(base, side)
    if block:
        text, count = re.subn(rf"\s*\b(WHERE|AND)\s+{MARK}\b", lambda m: "\n" + block, text)
        if count != 1:
            raise UnsupportedSQLError("the is_incremental() block cannot be placed back")

    def put(match: re.Match[str]) -> str:
        if match.group(1) == "this":
            return "{{ this }}"
        i = int(match.group(2))
        if match.group(1) == "ref":
            return f"{{{{ ref('{refs[i]}') }}}}"
        return f"{{{{ source('{sources[i][0]}', '{sources[i][1]}') }}}}"

    return PLACEHOLDER.sub(put, text).rstrip() + "\n"


def _translate(rewriter: Rewriter, text: str, side: Side) -> str:
    """One direction: real to fake (side `real`) or fake to real (side `fake`)."""
    template = parse(text)
    models = Models(rewriter)
    other: Side = "fake" if side == "real" else "real"
    step = rewriter._forward_one if side == "real" else rewriter._reverse_one
    if side == "real":
        refs = [rewriter.file_name(m) for m in template.refs]
        ref_columns = [[o.dst for o in models.outputs(models.real_name(m, "real"))] for m in template.refs]
    else:
        real_refs = [models.real_name(m, "fake") for m in template.refs]
        refs = real_refs
        ref_columns = [[o.src for o in models.outputs(m)] for m in real_refs]
    sources = _source_names(rewriter, template.sources, side == "real")
    stubs = [(REF.format(i), c) for i, c in enumerate(ref_columns)]
    tree = stubbed(rewriter, template, side, models)
    assert isinstance(tree, exp.Query)
    before = [p.alias_or_name for p in tree.selects]
    base = _unstub(rewriter, step(tree), other, stubs, [m for m, _ in sources])
    incremental = None
    if template.incremental is not None:
        own = _own_outputs(rewriter, template, side, models)
        tree = stubbed(rewriter, template, side, models, True, [o.src for o in own])
        incremental = _unstub(
            rewriter, step(tree), other, [*stubs, (THIS, [o.dst for o in own])], [m for m, _ in sources]
        )
    assert isinstance(base, exp.Query)
    outputs = dict(zip((b.lower() for b in before), (p.alias_or_name for p in base.selects), strict=False))
    return _config(template.configs, outputs) + _assemble(
        rewriter, other, base, incremental, refs, [w for _, w in sources]
    )


def forward(rewriter: Rewriter, text: str) -> str:
    out = _translate(rewriter, text, "real")
    # The template layer is checked too: back to real names, it must give the canonical original.
    if not _same(rewriter, reverse(rewriter.scratch(), out), normalize(rewriter, text)):
        raise UnsupportedSQLError("the dbt model does not survive the round trip")
    rewriter._guard.enforce(rewriter._guard.scan_text(out, "rewritten model"))
    return out


def _same(rewriter: Rewriter, a: str, b: str) -> bool:
    """Same model on the real side? Identifiers compare without case, like in SQL; values keep it."""
    from .rewriter import _comparable

    ta, tb = parse(a), parse(b)
    if (ta.incremental is None) != (tb.incremental is None) or ta.refs != tb.refs:
        return False
    if [(s.lower(), t.lower()) for s, t in ta.sources] != [(s.lower(), t.lower()) for s, t in tb.sources]:
        return False
    if [{k: str(v).lower() for k, v in c.items()} for c in ta.configs] != [
        {k: str(v).lower() for k, v in c.items()} for c in tb.configs
    ]:
        return False
    for incremental in (False, True):
        if incremental and ta.incremental is None:
            break
        sa = ta.variant(incremental).replace(THIS, "this_model")
        sb = tb.variant(incremental).replace(THIS, "this_model")
        if _comparable(rewriter.parse(sa, "real")[0]) != _comparable(rewriter.parse(sb, "real")[0]):
            return False
    return True


def reverse(rewriter: Rewriter, text: str) -> str:
    return _translate(rewriter, text, "fake")


def normalize(rewriter: Rewriter, text: str, side: Side = "real") -> str:
    template = parse(text)

    def tree(incremental: bool) -> exp.Expr:
        sql = template.variant(incremental)
        for i, (source, table) in enumerate(template.sources):
            sql = sql.replace(SRC.format(i), f"{source}.{table}")
        return _unstub(
            rewriter, rewriter._render(rewriter.parse(sql, side)[0], side), side, [], template.sources
        )

    incremental = tree(True) if template.incremental is not None else None
    body = _assemble(rewriter, side, tree(False), incremental, template.refs, template.sources)
    return _config(template.configs, None) + body


def analyze(rewriter: Rewriter, text: str, side: Side) -> list[Statement]:
    template, models = parse(text), Models(rewriter)
    this = None
    if template.incremental is not None:
        this = [o.src for o in _own_outputs(rewriter, template, side, models)]
    tree = stubbed(rewriter, template, side, models, template.incremental is not None, this)
    direction = "forward" if side == "real" else "reverse"
    return [Resolver(rewriter.config, direction, rewriter._scratch()).run(tree)]


def executable(text: str) -> str:
    """Mock SQL of a fake model for DuckDB, as a full refresh: refs read the model views."""
    template = parse(text)
    sql = template.variant(False)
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
