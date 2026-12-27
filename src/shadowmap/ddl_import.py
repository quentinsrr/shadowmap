"""Draft a mapping from existing DDL (for instance `pg_dump --schema-only`).

Real names come from the DDL. Fake names are neutral placeholders (`s1`, `t01`, `c01`) to be renamed by a
human: they are what the agent will read.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.tokens import Tokenizer, TokenType

from .config import ShadowConfig
from .dialects import sqlglot_name
from .errors import ConfigError

T = exp.DataType.Type
INTEGERS = {T.TINYINT: "SMALLINT", T.SMALLINT: "SMALLINT", T.INT: "INTEGER", T.BIGINT: "BIGINT"}
SIMPLE = {
    T.BOOLEAN: "BOOLEAN",
    T.DATE: "DATE",
    T.TIMESTAMP: "TIMESTAMP",
    T.DATETIME: "TIMESTAMP",
    T.UUID: "UUID",
    T.DOUBLE: "DOUBLE",
    T.FLOAT: "DOUBLE",
    T.TEXT: "VARCHAR",
    T.VARCHAR: "VARCHAR",
    T.NVARCHAR: "VARCHAR",
    T.CHAR: "VARCHAR",
    T.NCHAR: "VARCHAR",
}
APPROXIMATE = {T.TIMESTAMPTZ: "TIMESTAMP", T.TIMESTAMPLTZ: "TIMESTAMP", T.TIMESTAMPNTZ: "TIMESTAMP"}


@dataclass
class _Column:
    name: str
    type: str
    nullable: bool = True
    unique: bool = False
    primary_key: bool = False
    references: tuple[str, str, str | None] | None = None  # (schema, table, column or None for the key)
    min: float | None = None
    max: float | None = None


@dataclass
class _Table:
    schema: str
    name: str
    columns: dict[str, _Column] = field(default_factory=dict)

    def column(self, name: str) -> _Column | None:
        return self.columns.get(name.lower())


@dataclass
class DraftMapping:
    data: dict
    notes: list[str]

    def to_yaml(self) -> str:
        lines = [
            "# Drafted by `shadowmap init --from-ddl`. Private file: keep it outside the agent workspace.",
            "# Rename every fake name (s1, t01, c01...): fake names are what the agent reads.",
        ]
        lines += [f"# NOTE: {n}" for n in self.notes]
        head = {k: v for k, v in self.data.items() if k != "schemas"}
        lines.append(yaml.safe_dump(head, sort_keys=False).rstrip())
        lines.append("schemas:")
        for s in self.data["schemas"]:
            lines += [f"  - real: {_scalar(s['real'])}", f"    fake: {s['fake']}"]
            lines += [f"    dialect: {s['dialect']}"] if s.get("dialect") else []
            lines.append("    tables:")
            for t in s["tables"]:
                lines += [
                    f"      - real: {_scalar(t['real'])}",
                    f"        fake: {t['fake']}",
                    "        rows: 100",
                ]
                if t.get("arrays"):
                    lines.append(
                        f"        arrays: {yaml.safe_dump(t['arrays'], default_flow_style=True).strip()}"
                    )
                lines.append("        columns:")
                for c in t["columns"]:
                    flow = yaml.safe_dump(c, default_flow_style=True, sort_keys=False, width=10_000).strip()
                    lines.append(f"          - {flow}")
        return "\n".join(lines) + "\n"


def _scalar(value: str) -> str:
    return yaml.safe_dump(value, default_style=None).removesuffix("\n...\n").strip()


def _type(kind: exp.DataType, where: str, notes: list[str]) -> str:
    this = kind.this
    if this in INTEGERS:
        return INTEGERS[this]
    if this in SIMPLE:
        return SIMPLE[this]
    if this in APPROXIMATE:
        notes.append(f"{where}: {kind.sql()} becomes TIMESTAMP (time zone dropped)")
        return APPROXIMATE[this]
    if this in (T.JSON, T.JSONB):
        notes.append(f"{where}: {kind.sql()} becomes JSON, declare its keys under `keys` to query them")
        return "JSON"
    if this in (T.DECIMAL, T.BIGDECIMAL):
        params = [int(p.name) for p in kind.expressions if p.name.isdigit()]
        if not params:
            return "DOUBLE"
        precision, scale = params[0], params[1] if len(params) > 1 else 0
        if scale == 0 and precision <= 18:
            return "BIGINT" if precision > 9 else "INTEGER"
        return f"DECIMAL({min(precision, 38)},{min(scale, 38)})"
    notes.append(f"{where}: {kind.sql()} has no mock equivalent, it becomes VARCHAR")
    return "VARCHAR"


def _number(node: exp.Expr) -> float | None:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    negative = isinstance(node, exp.Neg)
    node = node.this if negative else node
    if isinstance(node, exp.Literal) and not node.is_string:
        return -float(node.this) if negative else float(node.this)
    return None


def _column_name(node: exp.Expr) -> str | None:
    while isinstance(node, (exp.Paren, exp.Cast)):
        node = node.this
    return node.name.lower() if isinstance(node, exp.Column) else None


def _check(table: _Table, condition: exp.Expr) -> None:
    """Simple numeric bounds are read into min/max, only to report them; anything else is ignored."""
    while isinstance(condition, exp.Paren):
        condition = condition.this
    if isinstance(condition, exp.And):
        _check(table, condition.this)
        _check(table, condition.expression)
        return
    if isinstance(condition, exp.Between):
        col = table.column(_column_name(condition.this) or "")
        low, high = _number(condition.args["low"]), _number(condition.args["high"])
        if col and low is not None and high is not None:
            col.min, col.max = low, high
        return
    bounds = {exp.GTE: "min", exp.GT: "min", exp.LTE: "max", exp.LT: "max"}
    for kind, side in bounds.items():
        if type(condition) is kind:
            name, value = _column_name(condition.this), _number(condition.expression)
            if name is None:  # constant on the left: 0 <= col
                name, value = _column_name(condition.expression), _number(condition.this)
                side = "max" if side == "min" else "min"
            col = table.column(name or "")
            if col and value is not None and col.type not in ("VARCHAR", "DATE", "TIMESTAMP", "BOOLEAN"):
                setattr(col, side, value)


# Clauses of an Oracle export (DBMS_METADATA, SQL Developer) that say nothing about the columns and that
# sqlglot cannot read: constraint states, index and identity options, every table property after the columns.
_STATES = {"ENABLE", "DISABLE", "VALIDATE", "NOVALIDATE", "RELY", "NORELY"}
_COLUMN_STARTS = {"NOT", "NULL", "DEFAULT", "CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "REFERENCES"}
_NAMES = {TokenType.STRING, TokenType.IDENTIFIER, TokenType.NATIONAL_STRING}


def _oracle_export(sql: str) -> str:
    """Drop what an Oracle export adds around the columns, outside quotes and strings."""
    tokens = Tokenizer(dialect=sqlglot_name("oracle")).tokenize(sql)
    word = [None if t.token_type in _NAMES else t.text.upper() for t in tokens]
    cut = [False] * len(tokens)
    i, table, alter, depth = 0, False, False, 0
    while i < len(tokens):
        kind = tokens[i].token_type
        if kind == TokenType.SEMICOLON:
            table, alter, depth = False, False, 0
        elif word[i] == "TABLE" and "CREATE" in word[max(0, i - 3) : i]:  # CREATE GLOBAL TEMPORARY TABLE
            table = True
        elif word[i] == "TABLE" and i and word[i - 1] == "ALTER":
            # ALTER TABLE ... ADD CONSTRAINT: no column list to close, the clauses sit at the top level.
            table, alter, depth = True, True, 1
        elif table and kind == TokenType.L_PAREN:
            depth += 1
        elif table and kind == TokenType.R_PAREN:
            depth -= 1
            if depth == 0 and not alter:  # end of the column list: the rest is table properties
                j = i + 1
                while j < len(tokens) and tokens[j].token_type != TokenType.SEMICOLON:
                    cut[j] = True
                    j += 1
                i, table = j, False
                continue
        elif table and depth >= 1 and i and tokens[i - 1].token_type in (TokenType.COMMA, TokenType.L_PAREN):
            pass  # first word of a column item: a column name (enable NUMBER), never a clause
        elif table and depth >= 1 and word[i] in _STATES:
            cut[i] = True
        elif (
            table
            and depth >= 1
            and (
                word[i] == "USING"
                and i + 1 < len(tokens)
                and word[i + 1] == "INDEX"
                or word[i] == "GENERATED"
            )
        ):
            # Index options, identity or virtual column clause: cut up to the next column item, keeping
            # NOT NULL and the like. In GENERATED BY DEFAULT ON NULL AS IDENTITY, DEFAULT and NULL belong to
            # the clause: column words end it only after IDENTITY or after the parenthesised expression.
            level, j, armed = depth, i, word[i] == "USING"
            while j < len(tokens):
                t = tokens[j].token_type
                if t == TokenType.SEMICOLON:
                    break
                if t == TokenType.L_PAREN:
                    level += 1
                elif t == TokenType.R_PAREN:
                    if level == depth:
                        break
                    level -= 1
                    armed = armed or level == depth
                elif level == depth and (t == TokenType.COMMA or armed and word[j] in _COLUMN_STARTS):
                    break
                armed = armed or word[j] == "IDENTITY"
                cut[j] = True
                j += 1
            i = j
            continue
        i += 1
    out, last = [], 0
    for token, drop in zip(tokens, cut, strict=True):
        if drop:
            out.append(sql[last : token.start])
            last = token.end + 1
    return "".join(out) + sql[last:]


class _Reader:
    def __init__(self, dialect: str, default_schema: str) -> None:
        self.dialect, self.default_schema = dialect, default_schema
        self.tables: dict[tuple[str, str], _Table] = {}
        self.notes: list[str] = []
        self.ignored = 0

    def _key(self, table: exp.Table) -> tuple[str, str]:
        return ((table.db or self.default_schema).lower(), table.name.lower())

    def _reference(self, ref: exp.Reference) -> tuple[str, str, list[str]]:
        target = ref.this
        cols = [c.name.lower() for c in target.expressions] if isinstance(target, exp.Schema) else []
        table = target.this if isinstance(target, exp.Schema) else target
        return (*self._key(table), cols)

    def _constraint(self, table: _Table, node: exp.Expr, name: str | None = None) -> None:
        label = f"{table.schema}.{table.name}" + (f" ({name})" if name else "")
        if isinstance(node, exp.PrimaryKey):
            for ident in node.expressions:
                col = table.column(ident.name)
                if col:
                    col.primary_key, col.nullable = True, False
        elif isinstance(node, exp.UniqueColumnConstraint):
            cols = node.this.expressions if isinstance(node.this, exp.Schema) else []
            if len(cols) == 1 and (col := table.column(cols[0].name)):
                col.unique = True
            elif len(cols) > 1:
                self.notes.append(f"{label}: composite UNIQUE ignored")
        elif isinstance(node, exp.ForeignKey):
            sources = [i.name.lower() for i in node.expressions]
            schema, target, cols = self._reference(node.args["reference"])
            if len(sources) != 1 or len(cols) > 1:
                self.notes.append(f"{label}: composite foreign key ignored")
                return
            col = table.column(sources[0])
            if col:
                col.references = (schema, target, cols[0] if cols else None)
        elif isinstance(node, exp.CheckColumnConstraint):
            _check(table, node.this)
        elif isinstance(node, exp.Constraint):
            for inner in node.expressions:
                self._constraint(table, inner, node.name)

    def _create(self, node: exp.Create) -> None:
        schema = node.this
        if not isinstance(schema, exp.Schema):
            self.notes.append(f"{node.this.sql()}: CREATE TABLE ... AS ignored, declare it by hand")
            return
        key = self._key(schema.this)
        table = self.tables.setdefault(key, _Table(*key))
        for item in schema.expressions:
            if not isinstance(item, exp.ColumnDef):
                self._constraint(table, item)
                continue
            where = f"{key[0]}.{key[1]}.{item.name}"
            kind = item.args.get("kind")
            col = _Column(item.name, _type(kind, where, self.notes) if kind else "VARCHAR")
            table.columns[item.name.lower()] = col
            for c in item.args.get("constraints") or []:
                k = c.args.get("kind")
                if isinstance(k, exp.NotNullColumnConstraint) and not k.args.get("allow_null"):
                    col.nullable = False
                elif isinstance(k, exp.PrimaryKeyColumnConstraint):
                    col.primary_key, col.nullable = True, False
                elif isinstance(k, exp.UniqueColumnConstraint):
                    col.unique = True
                elif isinstance(k, exp.Reference):
                    schema_, target, cols = self._reference(k)
                    col.references = (schema_, target, cols[0] if cols else None)
                elif isinstance(k, exp.CheckColumnConstraint):
                    _check(table, k.this)

    def read(self, sql: str) -> None:
        name = sqlglot_name(self.dialect)
        if name == sqlglot_name("oracle"):
            sql = _oracle_export(sql)
        try:
            chunks = _statements(sql, name)
        except SqlglotError as e:
            raise ConfigError(f"cannot read the DDL: {type(e).__name__}") from None
        statements: list[exp.Expr | None] = []
        for chunk in chunks:
            # Strict parsing, one statement at a time: lenient parsing keeps a table cut short without a word.
            try:
                statements += sqlglot.parse(chunk, dialect=name, error_level=ErrorLevel.RAISE)
            except SqlglotError:
                table = _TABLE.match(chunk)
                if table:
                    self.notes.append(f"{table[1]}: CREATE TABLE could not be read, declare it by hand")
                else:
                    self.ignored += 1
        for node in statements:
            if isinstance(node, exp.Create) and node.args.get("kind") == "TABLE":
                self._create(node)
            elif isinstance(node, exp.Alter) and node.args.get("kind") == "TABLE":
                table = self.tables.get(self._key(node.this))
                for action in node.args.get("actions") or []:
                    if table and isinstance(action, exp.AddConstraint):
                        for c in action.expressions:
                            self._constraint(table, c)
            elif isinstance(node, exp.Command) and (table := _TABLE.match(node.sql())):
                # Never count a table among the ignored statements: a missing table must be seen.
                self.notes.append(f"{table[1]}: CREATE TABLE could not be read, declare it by hand")
            elif node is not None:
                self.ignored += 1


_TABLE = re.compile(r"\s*CREATE\s+(?:GLOBAL\s+TEMPORARY\s+)?TABLE\s+([^\s(]+)", re.IGNORECASE)


def _statements(sql: str, dialect: str) -> list[str]:
    """Statements split on the semicolons the tokenizer sees, so none inside a string or a quoted name."""
    out, start = [], 0
    for token in Tokenizer(dialect=dialect).tokenize(sql):
        if token.token_type == TokenType.SEMICOLON:
            out.append(sql[start : token.start])
            start = token.end + 1
    out.append(sql[start:])
    return [c for c in out if c.strip()]


def _names(prefix: str, count: int, taken: set[str], width: int) -> list[str]:
    out, i = [], 0
    while len(out) < count:
        i += 1
        name = f"{prefix}{i:0{width}d}"
        if name not in taken:
            out.append(name)
    return out


def draft_mapping(
    sql: str, dialect: str = "postgres", default_schema: str = "public", taken: frozenset[str] = frozenset()
) -> DraftMapping:
    """`taken`: fake names already used, when the draft joins an existing mapping.

    For `mongodb`, `sql` holds sample documents or validators by collection (see `mongo_import`).
    """
    if dialect.lower() == "mongodb":
        from .mongo_import import draft_collections

        return draft_collections(sql, default_schema, taken)
    reader = _Reader(dialect, default_schema)
    reader.read(sql)
    if not reader.tables:
        raise ConfigError("no CREATE TABLE found in the DDL")
    notes = reader.notes
    real = {n for t in reader.tables.values() for n in (t.schema, t.name, *t.columns)}
    real |= taken
    schemas: dict[str, list[_Table]] = {}
    for table in reader.tables.values():
        schemas.setdefault(table.schema, []).append(table)
    fake_s = dict(zip(schemas, _names("s", len(schemas), real, 1), strict=True))
    fake_t = dict(zip(reader.tables, _names("t", len(reader.tables), real, 2), strict=True))

    def resolve(ref: tuple[str, str, str | None], where: str) -> tuple[_Table, _Column] | None:
        target = reader.tables.get(ref[:2])
        if target is None:
            notes.append(f"{where}: references {ref[0]}.{ref[1]}, absent from the DDL; link dropped")
            return None
        column = ref[2]
        if column is None:
            keys = [c for c in target.columns.values() if c.primary_key]
            if len(keys) != 1:
                notes.append(f"{where}: the referenced table has no single primary key; link dropped")
                return None
            column = keys[0].name
        found = target.column(column)
        if found is None:
            notes.append(f"{where}: unknown referenced column; link dropped")
            return None
        return target, found

    # Repair what an incomplete dump gets wrong instead of refusing the whole file.
    links: dict[tuple[str, str, str], tuple[_Table, _Column]] = {}
    for table in reader.tables.values():
        for col in table.columns.values():
            where = f"{table.schema}.{table.name}.{col.name}"
            found = resolve(col.references, where) if col.references else None
            if found is None:
                continue
            target, parent = found
            if parent is col:
                notes.append(f"{where}: references itself; link dropped")
                continue
            family = {"SMALLINT": "INTEGER", "BIGINT": "INTEGER"}
            if family.get(parent.type, parent.type.split("(")[0]) != family.get(
                col.type, col.type.split("(")[0]
            ):
                notes.append(f"{where}: type differs from the referenced column; link dropped")
                continue
            if not (parent.unique or [c for c in target.columns.values() if c.primary_key] == [parent]):
                # A foreign key implies a unique key on the other side: the dump just did not show it.
                parent.unique = True
                notes.append(
                    f"{target.schema}.{target.name}.{parent.name}: marked unique (a foreign key points to it)"
                )
            if target is table and not col.nullable:
                col.nullable = True
                notes.append(f"{where}: self-reference made nullable (the hierarchy needs roots)")
            links[(table.schema, table.name, col.name.lower())] = (target, parent)
    edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for (s, t_, c), (target, _) in sorted(links.items()):
        key, dest = (s, t_), (target.schema, target.name)
        if key == dest:
            continue

        def reaches(start: tuple[str, str], goal: tuple[str, str], seen: set) -> bool:
            if start == goal:
                return True
            seen.add(start)
            return any(reaches(n, goal, seen) for n in edges.get(start, ()) if n not in seen)

        if reaches(dest, key, set()):
            del links[(s, t_, c)]
            notes.append(f"{s}.{t_}.{c}: foreign key closes a cycle; link dropped")
            continue
        edges.setdefault(key, set()).add(dest)

    out = []
    bounded = 0
    for schema, tables in schemas.items():
        items = []
        for table in tables:
            fakes = _names("c", len(table.columns), real, 2)
            columns = []
            for fake, col in zip(fakes, table.columns.values(), strict=True):
                item: dict = {"real": col.name, "fake": fake, "type": col.type}
                if col.primary_key:
                    item["primary_key"] = True
                elif not col.nullable:
                    item["nullable"] = False
                if col.unique and not col.primary_key:
                    item["unique"] = True
                link = links.get((table.schema, table.name, col.name.lower()))
                if link:
                    item["references"] = f"{link[0].schema}.{link[0].name}.{link[1].name}"
                # CHECK bounds are business values (a ceiling, an age limit): min/max would show them to the
                # agent in the mock data and the contracts. They are counted, never copied.
                bounded += col.min is not None or col.max is not None
                columns.append(item)
            items.append({"real": table.name, "fake": fake_t[(table.schema, table.name)], "columns": columns})
        out.append({"real": schema, "fake": fake_s[schema], "tables": items})
    if bounded:
        notes.append(
            f"{bounded} column(s) have numeric CHECK bounds, not copied: the agent would see them."
            " Add mock min/max by hand if the queries need a range"
        )
    if reader.ignored:
        notes.append(f"{reader.ignored} other statement(s) ignored (indexes, grants, functions...)")
    data = {"version": 1, "seed": secrets.randbits(63), "real_dialect": dialect, "schemas": out}
    try:
        ShadowConfig.model_validate(data)
    except ValueError as e:
        raise ConfigError(f"the DDL gives an invalid mapping, fix it by hand after drafting:\n{e}") from e
    return DraftMapping(data, notes)
