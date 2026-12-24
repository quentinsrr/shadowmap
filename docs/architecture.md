# Architecture

shadowmap has two sides. The **real side** holds the mapping (`shadowmap.yaml`), the pseudonyms and the real
files; only the user runs it. The **fake side** is the workspace: fake names, mock data, nothing real. The
coding agent sees only the fake side. Every design choice below protects that boundary.

## Layers

Modules import only from the layers below them; there is no import cycle.

| Layer | Modules | Role |
|---|---|---|
| Base | `errors`, `dialects` | Error types; SQL dialect quirks (Oracle, builtin function lists) |
| Model | `config`, `pseudonyms`, `mapping_file` | The validated mapping (pydantic, `extra="forbid"`); fake names given on the fly; edits that keep YAML comments |
| Translation | `resolver`, `rewriter`, `mongo_expr`, `mongo`, `mongo_eval`, `dbt`, `dbt_yaml`, `lineage`, `contracts` | Name resolution on the sqlglot tree, and the translators built on it |
| Guards | `env_guard` | `LeakGuard`: no real name, real value or secret leaves for the agent |
| Workspace | `synth_db`, `workspace`, `review`, `replay`, `ddl_import`, `mongo_import`, `dbt_import` | Mock data, workspace generation, review of the agent's changes, importers |
| Facade | `project.Context`, `projects` | One object per mapping: config, pseudonyms, rewriter, guard, paths. The registry of projects |
| Entry points | `cli` (package: `base`, `translate`, `manage`, `agent`), `gui`, `mcp_server`, `proxy`, `sandbox`, `doctor` | Command line, local web page, MCP tools for the agent, agent sandbox |

Entry points go through `Context.load()` rather than assembling the pieces themselves. The MCP server receives
its objects from the command that starts it (dependency injection), so it never reads the real side.

## Translators: one strategy per dialect

`Rewriter` translates SQL in both directions: `forward` (real to fake) and `reverse` (fake to real).
`Rewriter.using(dialect)` returns the translator for another language, built once and cached: a `Rewriter` for
another SQL dialect, `MongoRewriter` for MongoDB queries (`.json`), `DbtYamlRewriter` for dbt property files.
All of them share the mapping and the pseudonym store, so a name has one pseudonym everywhere.

MongoDB translation is split in two: `mongo_expr._Core` walks names, paths, values and expressions; `mongo._Walk`
extends it with the pipeline stages.

`mongo` and `dbt_yaml` are imported inside `using()`, on first use. This keeps the start of every command fast
when a project has no MongoDB or dbt file. It does not break an import cycle: moving the imports to the top of
`rewriter.py` would work, only more slowly.

## Two guards, two jobs

1. **Each translator checks its own output for real names.** `Rewriter`, `MongoRewriter` and `DbtYamlRewriter`
   own a `LeakGuard(config)` built from the mapping alone. A real table or column name left in a reverse
   translation is a translator bug: the guard turns it into an error instead of an output.
2. **Each entry point checks what it sends to the agent for real values and secrets.** `Context.guard()` and
   the `LeakGuard` given to `McpServer` also hold the values of the real environment variables
   (`real_env_values`). Only the entry point knows the environment, so only it can check for them.

A new translator needs the first guard; a new way of talking to the agent needs the second.

## Errors

Every error is a `ShadowmapError`. An error the agent can see never quotes a real name or value:

- hints for unknown names (`resolver._hint`) only suggest names from the side of the query;
- when a round trip fails on the real side, `Rewriter._reverse_one` replaces the message with a generic one;
- `errors.describe()` turns OS errors into plain words for the user.

## Refuse rather than guess

A SQL construct the resolver does not handle raises `UnsupportedSQLError`. Nothing is passed through untranslated.
The fuzz tests (`tests/test_fuzz*.py`, `SHADOWMAP_FUZZ=5000`) check that translation round-trips and that real
names never reach the agent, including names slipped into aliases, literals and comments.
