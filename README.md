# shadowmap

Let a CLI agent work on a data project through a fake but executable twin: fake names, fake environment
variables, synthetic data. `shadowmap` rewrites your SQL for the agent (`forward`), checks what the agent
produces on a local DuckDB, then translates it back (`reverse`).

```
 real side (private)                        agent side (workspace/)
 shadowmap.yaml, real SQL  -- forward -->   sql/*.sql, schema.sql, .env
 pseudonym store           <-- reverse --   shadow.duckdb (synthetic)
        |                                          |
        +---- replay (dry-run) <-- contracts <-----+
```

## Quick start

Linux, Python 3.11+.

```bash
curl -fsSL https://raw.githubusercontent.com/quentinsrr/shadowmap/main/install.sh | bash
```

The installer creates its own environment in `~/.local/share/shadowmap` (from the system Python), the
`shadowmap` command in `~/.local/bin` and a **shadowmap** entry in the applications menu, then checks the
machine (`shadowmap doctor`). From a clone, run `./install.sh`; `./install.sh --uninstall` removes it all and
leaves your projects alone.

Then open **shadowmap** from the menu, or run `shadowmap gui`. The page guides each step:

1. **Projects → New project**: a name, a private folder, the DDL of each database with its dialect, and
   optionally the real SQL files.
2. **Mapping**: give the placeholder fake names (`t01`, `c01`…) readable names that reveal nothing.
3. **Overview → Generate**: builds the workspace the agent will see.
4. **Settings → Agent**: the agent's command and the hosts it may reach (its model API), then
   **Overview → Start in a terminal**.
5. **Review**: what the agent changed, checked and translated back; **Apply** writes it to the real files.

Run the page and every real-side command in your own terminal or from the menu, never from inside an agent.

What the agent sees and what it does not: [docs/threat-model.md](docs/threat-model.md). Read it before using
shadowmap on regulated data.

## Demo

```bash
cd examples/ecommerce
shadowmap generate --out /tmp/shadow-ws            # env, DuckDB, rewritten queries, leak scan
shadowmap validate -w /tmp/shadow-ws               # contracts on the synthetic tables
shadowmap slice --table orders --depth 2 --format mermaid

# The agent works isolated: only the workspace and the model API
shadowmap agent -w /tmp/shadow-ws --allow-host <model API host> -- <agent command>
# (stand-in without an agent: shadowmap sandbox -w /tmp/shadow-ws -- sed -i "s/<> 'cancelled'/= 'shipped'/" sql/monthly_revenue.sql)

shadowmap review -w /tmp/shadow-ws            # what changed, checks, real translation, diff
shadowmap review -w /tmp/shadow-ws --apply    # write accepted files to the real project, file by file
shadowmap gui -w /tmp/shadow-ws               # same review in a local web page, plus renaming of the mapping

# Or file by file
shadowmap validate -w /tmp/shadow-ws /tmp/shadow-ws/sql/monthly_revenue.sql
shadowmap reverse /tmp/shadow-ws/sql/monthly_revenue.sql --against sql/monthly_revenue.sql
shadowmap replay /tmp/shadow-ws/sql/monthly_revenue.sql -w /tmp/shadow-ws --contract monthly_revenue
```

Use `shadowmap init` to start your own mapping, or draft it from existing DDL:
`shadowmap init --from-ddl schema.sql` (for instance from `pg_dump --schema-only`), then rename the fake names.
Add another database, in its own dialect, with `shadowmap import-ddl other.sql --dialect oracle`. [The example](examples/ecommerce/shadowmap.yaml) shows
every section of the file.

## Commands

| Command | Role | Output visible to the agent |
|---|---|---|
| `init` | starter mapping with a random seed, or drafted with `--from-ddl` | no |
| `generate` | build the workspace, optionally a slice (`--table`, `--depth`) | yes |
| `rewrite` | real SQL to mock SQL | yes |
| `review` | changed files with checks and real diffs; `--apply` writes accepted ones; names SQL files left outside `sql/` and warns when the workspace is older than the mapping | **no** |
| `coverage` | tries to translate every real query; prints counts by failure kind only, safe to share; `--details` names files | **no** |
| `import-ddl` | add the schemas of another database, with its dialect | no |
| `import-dbt` | draft the mapping of a dbt project: sources, source names, models | no |
| `export-names` / `import-names` | rename fake names in bulk through a CSV (kind, scope, real, fake); also in the page | no |
| `scan` | look for real names, real values and secrets in any files before sharing them; gives line numbers, never the text | no |
| `mongo-run` | run a MongoDB query file on the mock collections of a workspace | yes |
| `projects` | list, `add` or `remove` the projects known to this machine (paths only) | no |
| `doctor` | check Python, the sandbox (bubblewrap, user namespaces), socat and a terminal | no |
| `gui` | local web page: overview (workspace, leak guard limits, regenerate, query coverage), review and apply (filters, diff, side by side, checks), mapping renames with checks, project settings and interface preferences | **no** |
| `reverse` | mock SQL to real SQL, or a diff with `--against` | **no** |
| `slice` | lineage around a table or column, JSON or Mermaid | yes, except with `--real` |
| `validate` | leak scan, then contracts on tables or queries | yes |
| `replay` | shadow check, translation, gates; executes nothing | **no** |
| `agent` | run a coding agent isolated: workspace, own home, model API only; default command `agent.command` | yes |
| `sandbox` | run a command that only sees the workspace, without network | yes |
| `env-wrap` | run a command with mock variables only, files stay readable | yes |
| `serve-mcp` | MCP over stdio: `describe_schema`, `run_query`, `validate_query`, `slice` | yes |

Exit codes: 0 success, 1 failed validation, 2 refused or invalid input. `sandbox` and `env-wrap`
return the code of the wrapped command.

MCP client configuration:

```json
{"mcpServers": {"shadowmap": {"command": "shadowmap",
  "args": ["serve-mcp", "--config", "/private/shadowmap.yaml", "--workspace", "/path/to/workspace"]}}}
```

### Local web page

`shadowmap gui` opens `http://127.0.0.1:<port>/?t=<token>` in the browser, or the page already running. Run it
outside any agent: the page shows real names. With `-c shadowmap.yaml` (or from a folder holding one), that
mapping is registered and opened. The page lists every project of `~/.config/shadowmap/projects.json`, creates
new ones from the DDL of one or several databases, and shows the equivalent command line of each operation.
**Quit** in the page stops the server.

- It listens on 127.0.0.1 only and checks the `Host` header (DNS rebinding).
- The first visit trades the URL token for an `HttpOnly`, `SameSite=Strict` cookie and drops it from the address bar; API calls also need the token in a header, which another site cannot send.
- Everything the agent wrote is displayed as text, under a strict Content-Security-Policy.
- Writes are serialised. A mapping file edited elsewhere since the page loaded is never overwritten (HTTP 409), and every save is validated as a whole before an atomic replace that keeps the YAML comments.
- Applying files reviews them again first; one file that is no longer ready stops the batch before anything is written.

### Several databases and dialects

One project may span databases of different dialects. Each schema may name its dialect, and each query pattern
too; the default is `real_dialect`:

```yaml
real_dialect: postgres
schemas:
  - {real: warehouse, fake: dw, tables: [...]}            # postgres
  - {real: PAIE, fake: payroll, dialect: oracle, tables: [...]}
queries:
  - sql/**/*.sql                                          # postgres
  - {path: /path/to/oracle_jobs/*.sql, dialect: oracle}
```

Pseudonyms are shared. A real file is translated back in the dialect of its pattern; a new file written by the
agent goes back in the dialect of the database it reads. A query mixing databases of different dialects is refused.

### JSON columns

JSON keys are often business terms, so they are names like any other. Declare them under `keys` of a
`type: JSON` column, dotted for nested keys:

```yaml
- {real: profil, fake: profile, type: JSON,
   keys: {adresse: address, adresse.ville: address.city, canal_prefere: channel}}
```

`profil->>'canal_prefere'`, `profil->'adresse'->>'ville'` (PostgreSQL), `JSON_VALUE(profil, '$.adresse.ville')`
(Oracle) and `profil->>'$.adresse.ville'` (DuckDB) are translated key by key; array indexes pass through. An
undeclared key, a path built at run time, an array index inside `#>`/`#>>` is refused;
`#>`/`#>>` and `jsonb_extract_path(_text)` with keys only come back as the equivalent `->`/`->>` chain. The
mock database fills each JSON value with the fake keys. Checked on PostgreSQL 17 (400 random queries mixing these
forms) and on Oracle 23ai (`JSON_VALUE`): same rows after the round trip. `JSON_QUERY` is refused: DuckDB has no
function that returns the same values.
MySQL and SQLite `->>` / `json_extract` paths are translated too; on BigQuery and Snowflake JSON paths are refused.

### dbt models

Query files may be dbt models: `{{ ref('model') }}`, `{{ source('schema', 'table') }}` and a leading
`{{ config(...) }}` (`materialized`, `unique_key`, `incremental_strategy`, `on_schema_change`) are translated.
A ref reads the output columns of the model it names, from that model's own file (the file stem is the model
name), and becomes `{{ ref('<pseudonym>') }}`; a source becomes `{{ source('<fake schema>', '<fake table>') }}`,
so the source name must be the schema name. Jinja comments are dropped. Incremental models are supported when the `{% if is_incremental() %}` block adds
one filter to the WHERE clause (`WHERE ...` or `AND ...`), with `{{ this }}` inside it: both versions of the
model are translated and the block is written back around the translated filter. Any other Jinja (`var()`,
macros, other blocks) is refused.

```yaml
queries: ["dbt_project/models/**/*.sql"]
```

`shadowmap import-dbt path/to/dbt_project` drafts all this from `target/manifest.json` and `target/catalog.json`
(run `dbt docs generate` first): the source tables with their columns and types in the adapter's dialect, the
models folder as a query pattern, and `dbt_sources` where a source name is not its schema:

```yaml
dbt_sources:
  erp.customers: raw_erp.customers   # {{ source('erp', 'customers') }} reads raw_erp.customers
```

Property files (`models/**/*.yml`, matched by a `queries` pattern) are translated too: model and column
names follow the models' output columns, `unique`, `not_null`, `accepted_values` (values translated like
literals) and `relationships` tests are kept, descriptions become reversible pseudonyms. `sources:` blocks are translated as
well (the source name becomes the fake schema, `schema` and `identifier` come back from `dbt_sources`;
`loaded_at_field` and `freshness` are kept). Other tests and other keys are refused. A file applied back is rewritten in canonical YAML: its comments are
not kept.

In the workspace every model is also a view, `dbt_models."<pseudonym>"`, so that `validate` and review run models
that read other models on the mock data.

### MongoDB

A schema with `dialect: mongodb` is a MongoDB database: its tables are collections, its columns are fields, and
nested fields are dotted names (`address.city`, with a fake name at each level). Queries are JSON files, the form
most pipelines keep them in (Python drivers, Airflow, dbt-style repositories). Checked on MongoDB 7: 1,000 random `find` and
`aggregate` queries return the same documents on real names and on their translation, apart from the order
MongoDB leaves undefined between ties. A query file:

```json
{"collection": "orders", "find": {"status": "paid"}, "projection": {"amount": 1}, "sort": {"created_at": -1}, "limit": 10}
{"collection": "orders", "aggregate": [{"$match": {...}}, {"$lookup": {...}}, {"$group": {...}}]}
```

`*.json` files matched by `queries` are MongoDB queries. They are translated on their structure, with the shape of
the document followed from stage to stage: `$match`, `$project`, `$addFields`/`$set`, `$unset`, `$group`, `$sort`,
`$limit`, `$skip`, `$sample`, `$unwind`, `$lookup` (with `let`/`pipeline`), `$count`, `$sortByCount`,
`$replaceRoot`/`$replaceWith`, `$facet`, `$bucket`, `$bucketAuto`, `$graphLookup`, `$setWindowFields`,
`$out`, `$merge`, query operators and most expression operators.
Values compared to fields are pseudonymised like SQL literals. An unknown field, operator or stage is refused;
`$where`, `$function` and JavaScript never pass.

The mapping of a database is drafted from sample documents or validators, one JSON object by collection
(`{"orders": [{...}, {...}], "events": {"$jsonSchema": {...}}}`):

```bash
shadowmap import-ddl samples.json --dialect mongodb --default-schema shop
```

A collection lists its array fields under `arrays` (real paths, such as `tags` or `lines` for `lines.sku` and
`lines.qty`); drafts fill it from the samples. Arrays inside arrays are not supported.

The workspace holds mock collections in `mongo/<database>/<collection>.jsonl` (`mongoimport` reads them). Array fields hold one to three elements.
`shadowmap mongo-run query.json -w workspace` runs a query on these mock collections, and the MCP server offers
the same as `run_mongo`. Review and `validate` run MongoDB files too, with a small engine that covers the common
stages and operators (including `$lookup` pipelines, `$graphLookup`, `$bucket` and document windows in
`$setWindowFields`); a query using something it does not implement is checked on its structure only (`SKIP
execution`), and queries that write (`$out`, `$merge`) are never run.

## Guarantees

- **Closed vocabulary.** Every identifier is resolved in its scope. Undeclared, ambiguous or colliding names
  raise an error; an AST node that no rule covers is refused.
- **Local names and values are hidden too.** Aliases, CTE names, file names, string literals and numbers compared
  to data (filters, `IN`, `BETWEEN`, inserted values, `CASE` results) become keyed pseudonyms (`x_...`,
  `lit_...`, nine-digit numbers). Technical numbers stay: `LIMIT`, function arguments, `ORDER BY 1`. They are reversible through `.shadowmap/pseudonyms.json`, which stays private.
  Aliases of one or two letters and ISO dates are kept; `safe_identifiers` and `safe_literals` extend that list.
- **Verified translation.** Each statement is translated back and compared before it is returned. What a
  dialect would drop or alter (`FOR UPDATE`, table properties, regex flags) raises an error.
- **Deterministic.** The same mapping and seed give the same data, variables and pseudonyms.
- **Scanned before publication.** The workspace is built aside and scanned (text, file names, DuckDB content)
  for real values, real names and secret patterns. Any finding cancels the publication.
- **Gated replay.** `RealExecutor.replay` refuses a failed check, a modified request, and writes unless they
  are enabled. Subclass it and implement `_execute` to connect a real database.

## Security model

Everything a coding agent reads (files, command outputs, error messages) is sent to the model provider. The
boundary is therefore the agent process, not the SQL: **the agent must never run on the real side, and the real
side must never run inside the agent.**

| Where | Who runs it | Commands |
|---|---|---|
| Your terminal, outside any agent | you | `init`, `generate`, `review`, `gui`, `rewrite`, `reverse`, `replay`, `slice` |
| `shadowmap agent -w workspace -- <agent>` | the agent | its own tools, on the workspace only |
| Either | either | `validate`, `serve-mcp` (fake names only, warnings name nothing) |

Errors given to the agent name only what it may see: an unknown name gets a close fake name as a hint, and a
failure that happens on the real side (the round-trip check, a referenced dbt model) is reported without its
message, which could quote real names. Every answer also goes through the leak guard.

Real-side commands refuse to start when they detect an agent session: list the variables your agent sets in its
commands under `agent.markers` in the mapping, or in `SHADOWMAP_AGENT_MARKERS` (needed for `init`, which runs
without a mapping). This prevents accidents; it is not a security boundary.

```yaml
agent:
  markers: [MY_AGENT_SESSION]     # variables the agent exports to the commands it runs
  hosts: [api.example.com]        # model API, the only host the agent may reach
  env: {DISABLE_TELEMETRY: "1"}   # extra variables inside the sandbox
```

`shadowmap agent` (Linux, bubblewrap and socat) gives the agent:

- the workspace as `/workspace`, system directories read-only, and a `/etc` reduced to TLS certificates and
  the time zone;
- its own home, `~/.local/state/shadowmap/agents/<id>`: no access to your own agent configuration, its memory, your
  other projects or their transcripts. Log in once inside; the credentials stay in that home;
- no network except HTTPS to the hosts listed in `agent.hosts` (or `--allow-host`), through a filtering proxy. Local services (databases on
  `localhost`) are out of reach. Blocked connections are listed when the agent exits; `--allow-host` adds one.

An agent started any other way (IDE extension, launched from your home) sees what your account sees.

**What the agent still learns**: the shape of the data (number of tables and columns, types, keys, nullability,
row counts), the structure of the queries (joins, aggregations, filters), and the fake names you chose. Choose
neutral fake names if the shape itself is sensitive. The seed keys the pseudonyms: keep it secret, and use the
random one from `init`.

The text scanner skips real names that are also SQL keywords, types or DuckDB functions (`date`, `year`),
words of the files shadowmap writes itself (`agents`, `schema`, `tables`...), names of one or two letters,
and real values shorter than four characters. Each command lists them in a warning. The AST
rewriter still translates such names.

## Limits of this version

- **Templating**: dbt models are translated when they use `ref`, `source`, `config`, `this` and one
  `{% if is_incremental() %}` filter (see [dbt models](#dbt-models)). Other Jinja (macros, loops, variables) is
  refused: render those models first.
- **DDL**: only `CREATE TABLE/VIEW ... AS SELECT` towards a declared table. `ALTER`, `DROP` and column
  definitions are refused.
- **SQL constructs refused**: `PIVOT`, `MATCH_RECOGNIZE`, `NATURAL JOIN`, `EXCLUDED` in `ON CONFLICT`, JSON paths outside
  [JSON columns](#json-columns), struct field access, `BY NAME`, user-defined types, catalog-qualified names, `USING` on columns whose fake
  names differ.
- **Oracle**: tested on a real Oracle 23ai with 41 queries (same rows after the round trip). Supported: `:1` and
  `:name` binds, `DUAL`, `ROWNUM <= n` without `ORDER BY` (becomes `LIMIT`), `SYSDATE`, `TRUNC`, `TO_CHAR` on
  dates, `DBMS_LOB.GETLENGTH/SUBSTR/INSTR`. Some forms come back standardised but valid: `NVL` as `COALESCE`,
  `DATE '...'` as `CAST`, `FETCH FIRST`, `LOCALTIMESTAMP` as `SYSDATE`, `CURRENT_TIMESTAMP` as `SYSTIMESTAMP`.
- **Functions**: builtins of the real dialect and of DuckDB are accepted (lists in `src/shadowmap/functions/`);
  other functions must be declared under `functions`, since their names may be business terms. A function that
  the target dialect lacks is refused instead of being emitted.
- **SQL built in code**: fragments assembled in Python (f-strings, `.format`, concatenation) are not
  statements and cannot be translated. Oracle catalog queries (`ALL_TABLES`...) are refused on purpose.
- **Dialects**: conversion relies on sqlglot. Functions without a DuckDB equivalent can fail during
  validation, and undeclared non-standard functions are refused. The round trip is exact on the AST, not on
  layout: formatting and comments are lost, some defaults become explicit, and `:name` parameters come
  back as `%(name)s` on PostgreSQL. PostgreSQL and Oracle are the tested dialects (2,000 random queries of the test
  suite on PostgreSQL 17 and 1,000 on Oracle 23ai return the same rows before and after the round trip); the others rely on sqlglot alone.
- **Case**: names are matched case-insensitively and rendered with the case declared in the mapping.
- **Masked values change mock results**: `WHERE montant > 1000` runs on the mock as `> 683215407`, so rows and
  contracts measured on the mock no longer reflect the filter. The real query comes back exact. Set
  `mask_numbers: false`, or list harmless values in `safe_literals`, when numbers are not sensitive.
- **Files**: `.sql` queries and dbt models, `.json` MongoDB queries and `.yml` dbt property files are rewritten;
  queries embedded in Python or other code are not.
- **Scale**: measured on a fictional mapping of 1,000 tables and 30,000 columns: validation 1 s, a query
  translation 5 ms, a leak scan about 6 MB/s even on text dense with real names. A mock database of 300 tables
  builds in about 2 s, one of 2,000 tables (20 columns, 50 rows each) in about 7 s, a table of 200,000 rows
  and 10 columns in about 4 s.
- **Synthetic data**: simple independent distributions, no correlation between columns, no foreign key cycles
  between tables, rows held in memory.
- **DDL import**: repairs incomplete dumps instead of failing (a referenced column becomes unique, a foreign key
  closing a cycle is dropped) and lists each repair at the top of the drafted file.
- **Contracts** prove conformity on synthetic data, not performance or results on real data.
- **Replay** ships with a dry-run executor only.

## Development

Layers, translators, guards and error rules: [docs/architecture.md](docs/architecture.md).

```
src/shadowmap/
  config.py  ddl_import.py  dialects.py      mapping, drafting, dialect support (functions/*.txt)
  pseudonyms.py  resolver.py  rewriter.py    names, scopes, verified translation
  lineage.py  contracts.py  replay.py        analysis and gates
  review.py                                  baseline and review of the agent's work
  project.py  projects.py  mapping_file.py    real-side operations, project registry, in-place mapping edits
  gui.py, gui.html                           local web page: server and single-file interface
  synth_db.py  env_guard.py  workspace.py    what the agent receives
  sandbox.py  proxy.py  mcp_server.py  cli/   how it is used (cli/: one module per command group)
```

```bash
ruff check . && ruff format --check . && pyright && pytest
SHADOWMAP_FUZZ=5000 pytest tests/test_fuzz.py   # random queries compared on two twin databases
SHADOWMAP_REAL=1 pytest tests/test_real_engines.py   # same check on PostgreSQL 17, Oracle 23ai and MongoDB 7 in throwaway Docker containers
                                                    # (also run weekly on GitHub: workflow real-engines)
```

## License

MIT
