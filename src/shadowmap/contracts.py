"""Data contracts checked on the mock database. Reports only contain fake names."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import duckdb
from pydantic import BaseModel, Field
from sqlglot import exp

from . import dbt
from .config import MONGODB, TYPE_FAMILIES, OutputColumn, QueryContract, ShadowConfig, TableKey
from .errors import ShadowmapError
from .rewriter import Rewriter


class Check(BaseModel):
    name: str
    status: Literal["pass", "fail", "skip"]
    detail: str = ""


class Report(BaseModel):
    subject: str
    checks: list[Check] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        """An empty report proves nothing, so it is not a success."""
        return any(c.status == "pass" for c in self.checks) and all(c.status != "fail" for c in self.checks)

    def add(self, name: str, passed: bool, detail: str = "") -> bool:
        self.checks.append(
            Check(name=name, status="pass" if passed else "fail", detail="" if passed else detail)
        )
        return passed

    def to_text(self) -> str:
        marks = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}
        lines = [f"{'OK' if self.ok else 'KO'}  {self.subject}"]
        lines += [
            f"  {marks[c.status]}  {c.name}" + (f": {c.detail}" if c.detail else "") for c in self.checks
        ]
        return "\n".join(lines) + "\n"


def type_family(name: str) -> str:
    try:
        base = exp.DataType.build(name, dialect="duckdb").this.value
    except Exception:  # sqlglot raises several error types on exotic names
        return name.lower()
    if base in ("HUGEINT", "INT128", "UINT", "UBIGINT", "USMALLINT", "UTINYINT"):
        return "int"
    return next((f for f, names in TYPE_FAMILIES.items() if base in names), base.lower())


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _count(con: duckdb.DuckDBPyConnection, sql: str) -> int:
    row = con.execute(sql).fetchone()
    return int(row[0]) if row else 0


def _column_checks(
    con: duckdb.DuckDBPyConnection, report: Report, relation: str, label: str, c: OutputColumn
) -> None:
    """Value rules shared by tables and query results."""
    name = f'"{c.name}"'

    def none(rule: str, predicate: str) -> None:
        bad = _count(con, f"SELECT count(*) FROM {relation} WHERE {predicate}")
        report.add(f"{label}.{c.name} {rule}", bad == 0, f"{bad} row(s)")

    if not c.nullable:
        none("not null", f"{name} IS NULL")
    if c.unique:
        bad = _count(con, f"SELECT count({name}) - count(DISTINCT {name}) FROM {relation}")
        report.add(f"{label}.{c.name} unique", bad == 0, f"{bad} duplicate(s)")
    if c.min is not None:
        none(f">= {c.min:g}", f"{name} < {c.min!r}")
    if c.max is not None:
        none(f"<= {c.max:g}", f"{name} > {c.max!r}")
    if c.regex is not None:
        none("regex", f"NOT regexp_full_match(CAST({name} AS VARCHAR), {_quote(c.regex)})")


def check_tables(
    con: duckdb.DuckDBPyConnection, config: ShadowConfig, only: set[TableKey] | None = None
) -> Report:
    report = Report(subject="tables")
    for key, (schema, table) in config.tables.items():
        if only is not None and key not in only:
            continue
        label = f"{schema.fake}.{table.fake}"
        actual = {
            r[0]: r[1]
            for r in con.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_schema = ? AND table_name = ?",
                [schema.fake, table.fake],
            ).fetchall()
        }
        if not report.add(f"{label} exists", bool(actual), "table missing from the mock database"):
            continue
        for c in table.columns:
            found = actual.get(c.fake)
            good = found is not None and type_family(found) == c.family
            if not report.add(f"{label}.{c.fake} type", good, f"expected {c.type}, found {found}"):
                continue
            rule = OutputColumn(
                name=c.fake,
                nullable=c.nullable,
                unique=table.is_unique(c),
                min=c.min,
                max=c.max,
                regex=c.regex,
            )
            _column_checks(con, report, label, label, rule)
            if c.references:
                (ps, pt, _), parent = config.lookup(c.references)
                p_schema, p_table = config.tables[(ps, pt)]
                target = f"{p_schema.fake}.{p_table.fake}"
                orphans = _count(
                    con,
                    f"SELECT count(*) FROM {label} c WHERE c.{c.fake} IS NOT NULL AND NOT EXISTS "
                    f"(SELECT 1 FROM {target} p WHERE p.{parent.fake} = c.{c.fake})",
                )
                report.add(f"{label}.{c.fake} foreign key", orphans == 0, f"{orphans} orphan(s)")
        if len(table.key) > 1:
            cols = ", ".join(c.fake for c in table.key)
            bad = _count(
                con, f"SELECT count(*) FROM (SELECT 1 FROM {label} GROUP BY {cols} HAVING count(*) > 1)"
            )
            report.add(f"{label} primary key", bad == 0, f"{bad} duplicate key(s)")
    return report


def check_projection(config: ShadowConfig, rewriter: Rewriter, sql: str, report: Report) -> bool:
    """Is the query translatable, and does its real version read and return the same columns?"""
    try:
        mock = rewriter.analyze(sql, "fake")
        translated = rewriter.reverse(sql)
    except ShadowmapError as e:
        return report.add("translation", False, str(e))
    try:
        real = rewriter.analyze(translated, "real")
    except ShadowmapError as e:
        # The message could quote real names: only its type is reported.
        return report.add("translation", False, f"the real version is rejected ({type(e).__name__})")
    report.add("translation", True)
    same = len(mock) == len(real) == 1 and (
        mock[0].reads == real[0].reads
        and mock[0].target == real[0].target
        and mock[0].writes == real[0].writes
        and [o.origins for o in mock[0].outputs] == [o.origins for o in real[0].outputs]
    )
    return report.add("projection compatible with the real schema", same, "columns differ after translation")


def check_query(
    con: duckdb.DuckDBPyConnection,
    config: ShadowConfig,
    sql: str,
    contract: QueryContract | None = None,
    rewriter: Rewriter | None = None,
    subject: str = "query",
) -> Report:
    """Shadow check of one mock statement. Writes are rolled back."""
    rewriter = rewriter or Rewriter(config)
    report = Report(subject=subject)
    if dbt.is_template(sql):
        return _check_model(con, config, sql, contract, rewriter, report)
    try:
        trees = rewriter.parse(sql, "fake")
    except ShadowmapError as e:
        report.add("parse", False, str(e))
        return report
    if not report.add("single statement", len(trees) == 1, f"{len(trees)} statements found"):
        return report
    if not check_projection(config, rewriter, sql, report):
        return report

    tree = trees[0]
    rendered = tree.sql(dialect="duckdb", comments=False)
    con.execute("BEGIN")
    try:
        if not isinstance(tree, exp.Query):
            _check_write(con, config, rewriter, rendered, sql, contract, report)
            return report
        try:
            con.execute(f"CREATE TEMP TABLE shadow_result AS {rendered}")
        except duckdb.Error as e:
            report.add("execution", False, str(e).splitlines()[0])
            return report
        report.add("execution", True)
        if contract:
            _check_result(con, contract, report)
        return report
    finally:
        con.execute("ROLLBACK")


def _check_write(
    con: duckdb.DuckDBPyConnection,
    config: ShadowConfig,
    rewriter: Rewriter,
    rendered: str,
    sql: str,
    contract: QueryContract | None,
    report: Report,
) -> None:
    if contract:
        report.add("contract applies", False, "query contracts need a SELECT")
        return
    try:
        con.execute(rendered)
    except duckdb.Error as e:
        report.add("execution", False, str(e).splitlines()[0])
        return
    report.add("execution", True)
    target = rewriter.analyze(sql, "fake")[0].target
    # Children of the target may be orphaned by the write, so every table is checked.
    if target:
        report.checks += check_tables(con, config).checks


def _check_result(con: duckdb.DuckDBPyConnection, contract: QueryContract, report: Report) -> None:
    actual = [(r[0], r[1]) for r in con.execute("DESCRIBE shadow_result").fetchall()]
    expected = [c.name for c in contract.columns]
    found = [a[0] for a in actual]
    if not report.add("projection", found == expected, f"expected {expected}, found {found}"):
        return
    for c, (_, actual_type) in zip(contract.columns, actual, strict=True):
        if c.type is not None:
            good = type_family(actual_type) == type_family(c.type)
            report.add(f"result.{c.name} type", good, f"expected {c.type}, found {actual_type}")
        try:
            _column_checks(con, report, "shadow_result", "result", c)
        except duckdb.Error as e:
            report.add(f"result.{c.name} rules", False, str(e).splitlines()[0])
            return
    rows = _count(con, "SELECT count(*) FROM shadow_result")
    report.add(f"at least {contract.min_rows} row(s)", rows >= contract.min_rows, f"{rows} row(s)")


def check_mongo(
    config: ShadowConfig, rewriter: Rewriter, text: str, subject: str = "query", workspace: Path | None = None
) -> Report:
    """A MongoDB query file is checked on its structure, then run on the mock collections when it can be."""
    report = Report(subject=subject)
    mongo = rewriter.using(MONGODB)
    try:
        mock = mongo.analyze(text, "fake")
    except ShadowmapError as e:
        report.add("parse", False, str(e))
        return report
    report.add("parse", True)
    try:
        real = mongo.analyze(mongo.reverse(text), "real")
    except ShadowmapError as e:
        report.add("translation", False, str(e))
        return report
    report.add("translation", True)
    report.add(
        "collections compatible with the real schema",
        mock[0].reads == real[0].reads and mock[0].target == real[0].target,
        "collections differ after translation",
    )
    if workspace is None:
        report.checks.append(Check(name="execution", status="skip", detail="no workspace given"))
    elif mock[0].target is not None or '"$out"' in text or '"$merge"' in text:
        report.checks.append(Check(name="execution", status="skip", detail="queries that write are not run"))
    else:
        from .mongo_eval import NotRunnable, QueryError, run_query

        try:
            run_query(workspace, text)
            report.add("execution", True)
        except NotRunnable as e:
            report.checks.append(
                Check(name="execution", status="skip", detail=f"not supported on mocks: {e}")
            )
        except QueryError as e:
            report.add("execution", False, str(e))
    return report


def _check_model(
    con: duckdb.DuckDBPyConnection,
    config: ShadowConfig,
    text: str,
    contract: QueryContract | None,
    rewriter: Rewriter,
    report: Report,
) -> Report:
    """A dbt model: translated through its template, run with refs reading the model views."""
    try:
        dbt.parse(text)
    except ShadowmapError as e:
        report.add("parse", False, str(e))
        return report
    report.add("parse", True)
    if not check_projection(config, rewriter, text, report):
        return report
    con.execute("BEGIN")
    try:
        try:
            con.execute(f"CREATE TEMP TABLE shadow_result AS {dbt.executable(text)}")
        except duckdb.Error as e:
            report.add("execution", False, str(e).splitlines()[0])
            return report
        report.add("execution", True)
        if contract:
            _check_result(con, contract, report)
        return report
    finally:
        con.execute("ROLLBACK")


def check_properties(rewriter: Rewriter, text: str, subject: str = "properties") -> Report:
    """A dbt property file: checked on its structure and translation; its tests run with dbt, not here."""
    report = Report(subject=subject)
    properties = rewriter.using("dbt")
    try:
        properties.analyze(text, "fake")
    except ShadowmapError as e:
        report.add("parse", False, str(e))
        return report
    report.add("parse", True)
    try:
        properties.reverse(text)
    except ShadowmapError as e:
        report.add("translation", False, str(e))
        return report
    report.add("translation", True)
    report.checks.append(Check(name="execution", status="skip", detail="dbt tests are run by dbt"))
    return report
