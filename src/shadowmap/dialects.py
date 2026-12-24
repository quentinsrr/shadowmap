"""Dialect support: small sqlglot extensions and the builtin functions of each real dialect."""

from __future__ import annotations

from functools import lru_cache
from importlib import resources

import duckdb
from sqlglot import exp
from sqlglot.dialects.oracle import Oracle
from sqlglot.tokens import TokenType

# DATE_TRUNC units as Oracle TRUNC format models.
TRUNC_UNITS = {
    "YEAR": "YYYY",
    "QUARTER": "Q",
    "MONTH": "MM",
    "WEEK": "IW",
    "DAY": "DD",
    "HOUR": "HH",
    "MINUTE": "MI",
}


def _trunc(self: Oracle.Generator, node: exp.Expr) -> str:
    unit = node.args.get("unit")
    name = unit.name.upper() if unit is not None else "DAY"
    if name not in TRUNC_UNITS:
        self.unsupported(f"TRUNC has no {name} unit")
    return self.func("TRUNC", node.this, exp.Literal.string(TRUNC_UNITS.get(name, name)))


class ShadowOracle(Oracle):
    """Oracle with positional binds (`:1`); DATE_TRUNC written as TRUNC (sqlglot emits TIMESTAMP_TRUNC)."""

    class Parser(Oracle.Parser):
        COLON_PLACEHOLDER_TOKENS = Oracle.Parser.COLON_PLACEHOLDER_TOKENS | {TokenType.NUMBER}

    class Generator(Oracle.Generator):
        TRANSFORMS = {
            **Oracle.Generator.TRANSFORMS,
            exp.TimestampTrunc: _trunc,
            exp.DateTrunc: _trunc,
            exp.Localtimestamp: lambda *_: "SYSDATE",  # see canonical()
            exp.CurrentTimestamp: lambda *_: "SYSTIMESTAMP",
        }

        def select_sql(self, expression: exp.Select) -> str:
            # Oracle (before 23ai) needs a FROM clause: DUAL comes back where the mock had none.
            if not expression.args.get("from_"):
                expression = expression.copy()
                expression.set("from_", exp.From(this=exp.to_table("DUAL")))
            return super().select_sql(expression)


def _rownum(select: exp.Select) -> None:
    """`WHERE ... AND ROWNUM <= n` is LIMIT n, unless the query sorts (ROWNUM is applied before ORDER BY)."""
    where = select.args.get("where")
    if where is None or select.args.get("order") or select.args.get("limit"):
        return
    terms, limit = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this], None
    for term in terms:
        if not isinstance(term, (exp.EQ, exp.LTE, exp.LT)) or not isinstance(term.this, exp.Column):
            continue
        if term.this.name.upper() != "ROWNUM" or term.this.table:
            continue
        value = term.expression
        if not (isinstance(value, exp.Literal) and not value.is_string and value.this.isdigit()):
            continue
        n = int(value.this) - (1 if isinstance(term, exp.LT) else 0)
        if isinstance(term, exp.EQ) and n != 1:
            continue
        limit = (term, n)
        break
    if limit is None:
        return
    rest = [t for t in terms if t is not limit[0]]
    select.set("where", exp.Where(this=exp.and_(*rest)) if rest else None)
    select.set("limit", exp.Limit(expression=exp.Literal.number(limit[1])))


LOB_FUNCTIONS = {"GETLENGTH", "SUBSTR", "INSTR"}


def canonical(tree: exp.Expr, dialect: str) -> exp.Expr:
    """Rewrite real-dialect idioms that have no mock equivalent into standard nodes, before translation."""
    if dialect.lower() != "oracle":
        return tree
    for node in list(tree.find_all(exp.ToChar)):
        fmt = node.args.get("format")
        # TO_CHAR on a date: a format made of date elements, never of digits (999.99 is numeric).
        if isinstance(fmt, exp.Literal) and fmt.is_string and not any(c in fmt.this for c in "09$"):
            node.replace(exp.TimeToStr(this=node.this, format=ShadowOracle().format_time(fmt)))
    for node in list(tree.find_all(exp.CurrentTimestamp)):
        # SYSDATE is local server time: the mock uses LOCALTIMESTAMP, which comes back as SYSDATE.
        # (sqlglot would turn it into CURRENT_TIMESTAMP AT TIME ZONE 'UTC', shifting every date filter.)
        if node.args.get("sysdate"):
            node.replace(exp.Localtimestamp())
    for node in list(tree.find_all(exp.Systimestamp)):
        node.replace(exp.CurrentTimestamp())
    for select in list(tree.find_all(exp.Select)):
        source = select.args.get("from_")
        if (
            source
            and isinstance(source.this, exp.Table)
            and not source.this.db
            and not select.args.get("joins")
        ):
            if source.this.name.upper() == "DUAL" and not source.this.alias:
                select.set("from_", None)
        _rownum(select)
    for dot in list(tree.find_all(exp.Dot)):
        call = dot.expression
        if not (isinstance(call, exp.Anonymous) and dot.this.name.upper() == "DBMS_LOB"):
            continue
        args, name = call.expressions, call.name.upper()
        if name == "GETLENGTH" and len(args) == 1:
            dot.replace(exp.Length(this=args[0]))
        elif name == "SUBSTR" and 1 <= len(args) <= 3:
            amount = args[1] if len(args) > 1 else exp.Literal.number(32767)
            offset = args[2] if len(args) > 2 else exp.Literal.number(1)
            dot.replace(exp.Substring(this=args[0], start=offset, length=amount))
        elif name == "INSTR" and len(args) == 2:
            dot.replace(exp.StrPosition(this=args[0], substr=args[1]))
    return tree


ALIASES = {"oracle": "shadoworacle"}
# Written like functions but part of the SQL grammar, in every dialect.
SYNTAX = frozenset(
    "CAST TRY_CAST EXTRACT COALESCE NULLIF TRIM POSITION SUBSTRING OVERLAY EXISTS IN ANY ALL SOME "
    "CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP LOCALTIME LOCALTIMESTAMP INTERVAL GROUPING".split()
)


def sqlglot_name(dialect: str) -> str:
    return ALIASES.get(dialect.lower(), dialect)


def duckdb_rows(sql: str) -> list[tuple]:
    """Rows of a catalog query, on a private connection closed at once.

    DuckDB's default connection is shared by every thread and refuses concurrent calls (the GUI is threaded).
    """
    with duckdb.connect() as con:
        return con.sql(sql).fetchall()


@lru_cache(maxsize=8)
def builtins(dialect: str) -> frozenset[str]:
    """Upper-case builtin function names; empty when the dialect has no list."""
    if dialect == "duckdb":
        rows = duckdb_rows("SELECT DISTINCT function_name FROM duckdb_functions()")
        return SYNTAX | {r[0].upper() for r in rows}
    try:
        text = resources.files("shadowmap.functions").joinpath(f"{dialect.lower()}.txt").read_text()
    except FileNotFoundError:
        return frozenset()
    lines = (line for line in text.splitlines() if not line.startswith("#"))
    return SYNTAX | {word.upper() for line in lines for word in line.split()}
