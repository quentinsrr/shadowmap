# Changelog

## Unreleased

### Fixed

- Drafting from DDL no longer copies the numeric bounds of `CHECK` constraints into `min`/`max`: the agent
  saw them in the mock data and the contracts, while `mask_numbers` hid the same values in queries. A note
  counts the columns concerned.
- Oracle DDL exports (`DBMS_METADATA.GET_DDL`, SQL Developer) are read whole: `ENABLE`, `NOVALIDATE`,
  `USING INDEX`, identity and virtual column clauses, and table properties after the columns (LOB storage,
  partitions) no longer make a table unreadable.
- A `CREATE TABLE` that cannot be read gets a note naming it. Before, it was counted among the ignored
  statements (indexes, grants), or kept cut short without a word.

### Documentation

- `docs/threat-model.md`: what the agent and the model provider see, what they do not, and what must be trusted.

## 0.8.0 - 2026-12-24

### Added
- Page: choose the workspace folder of a new project, edit the name and paths of a project ("Edit paths"),
  and set default folders for new projects and workspaces (Projects page).
- `SHADOWMAP_REAL=1 pytest tests/test_real_engines.py`: round trips, JSON paths included, checked on PostgreSQL 17, Oracle 23ai and
  MongoDB 7, each in a throwaway Docker container; the mock MongoDB engine is compared with MongoDB too.
  Also run weekly on GitHub (workflow `real-engines`).
- `review` names SQL files left outside `sql/`, and warns when the mapping is newer than the workspace.
- `scan` gives the line numbers of each finding, never the text found.
- `docs/architecture.md`: layers, translators, the two guards, error rules.

### Changed
- Two projects can no longer share or nest workspaces, and no mapping file can sit inside a workspace
  (the agent would read it; regenerating would delete it).
- An unknown column, table, function, JSON key, dbt ref, or MongoDB field or collection (agent side) suggests a close name of the same side (real names for real SQL, fake names for the agent).
- A folder or a missing file given as a query file gets a clear error instead of an OS error.
- `generate` says why a table with `rows: 0` is empty. The workspace guide asks for new queries in `sql/`.
- `init` says its mapping is an example; `generate` notes when no query goes to the agent; `slice` suggests a
  close name of the same side.
- Code structure: CLI split by command group (`cli/`), MongoDB translation split (`mongo_expr`), page routes
  declared with `@get`/`@post`, resolver `expr()`, review and mock-row synthesis split into named steps.
- Type checking: pyright (standard mode) runs in CI; sqlglot nodes are typed `exp.Expr`, their real base class.

### Fixed
- Mock data: DECIMAL(p, s) values fit their precision (DECIMAL(3,2) failed with a conversion error).
- Page: concurrent requests no longer fail with "connection is busy" (DuckDB lookups use private connections).

## 0.7.0

### Added
- Page and CSV: JSON keys are rows that can be renamed; renaming a parent key renames its nested keys.
- PostgreSQL `#>`, `#>>` and `jsonb_extract_path(_text)` with key paths are translated; they come back as the
  equivalent `->`/`->>` chain.
- Page: a new parent name shows at once on nested JSON keys and MongoDB fields, before saving.

### Fixed
- MongoDB mock engine, checked against MongoDB 7: nested inclusions keep an empty parent and project arrays
  of sub-documents, absent fields leave their key out of `$project` and `$group` keys, and included fields
  come first in document order; numbers and booleans turn into strings as in MongoDB (`42.0` is `"42"`).
- Forward translation also checks that the way back is writable in the real dialect: an Oracle query with
  `->>` was accepted, then its unchanged workspace file could not be reversed.
- `AGENTS.md` tells the agent to read JSON keys with `JSON_VALUE` when a JSON column lives in Oracle: `->>`
  written by the agent was refused there.
- 0.6.0 listed `JSON_QUERY` as translated: it is refused, the mock database has no equivalent that returns
  the same values. `JSON_VALUE` is checked on Oracle 23ai (same rows after the round trip).
- PostgreSQL: a JSON path of several keys (`json_extract_path_text(col, 'a', 'b')`) was refused; it no longer
  comes back as `->> 'a' ->> 'b'`.
- Page: renaming sibling MongoDB fields or JSON keys in one save no longer puts back the old parent name.
- Page: Suggest gave `undefined01` for JSON keys and a flat name for nested ones; it now keeps the parent path.
- JSON paths are refused up front on BigQuery and Snowflake: on Snowflake the forward translation passed but
  could not be reversed. MySQL and SQLite paths are translated.

### Reliability
- Checked on real engines in throwaway containers: on PostgreSQL 17, 2,000 random queries and 400 JSON path
  queries return the same rows before and after the round trip; on Oracle 23ai, 1,000 random queries and
  `JSON_VALUE` queries do too;
  on MongoDB 7, 1,000 random queries give the same documents on real names and on their translation.
- The injection fuzz covers Oracle and reverses every query it accepts.

## 0.6.0

### Added
- **JSON columns**: a `type: JSON` column declares its keys under `keys` (dotted when nested). `->`, `->>`,
  `JSON_VALUE` and DuckDB `'$.a.b'` paths are translated key by key; undeclared keys stay
  refused. The mock database fills JSON values with the fake keys and `manifest.json` lists them.
- `import-ddl`: `json` and `jsonb` columns become `JSON`, with a note to declare their keys.
- dbt: incremental models, source names that differ from schemas (`dbt_sources`), `import-dbt` from
  `manifest.json` and `catalog.json`, property files (models and sources blocks).
- `AGENTS.md` explains allowed values, JSON keys and masked string constants.

### Reliability
- Injection fuzz: real names slipped into aliases, literals, comments, function names and JSON keys, in
  SQL and MongoDB, must be refused or leave nothing for the leak guard to find.
- JSON differential fuzz: same rows on a real twin and on its translation.
- Words of `AGENTS.md`, `manifest.json` and the DDL can no longer be taken for real names (a real table
  named `collection` or `projection` blocked every workspace).

### Performance
- Leak scan: names are indexed by first word and length instead of one regex alternation. 600 KB against
  30,000 names: 19 s to 0.1 s; text dense with names sharing a prefix stays linear (about 6 MB/s).
- Mock data: one list per column with `UNNEST`, no pydantic equality in the row loop, self references
  without rescanning earlier rows. 300 tables: 9.8 s to 2.3 s; 200,000 rows x 10 columns: 18 s to 3.8 s.

### Documentation
- README: JSON columns, limits updated for dbt, MongoDB and property files, measured scale figures.
