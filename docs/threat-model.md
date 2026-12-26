# Threat model

shadowmap lets a coding agent work on a confidential data project through a fake but executable twin. This page
says what the twin hides, what it does not hide, and who must be trusted. Read it before you use shadowmap on
regulated data (health, HR, finance).

shadowmap is **pseudonymisation, not anonymisation**. The agent never sees real names, real values or real
secrets. It does see the shape of your project and the logic of your queries.

## Parties

| Party | Sees | Trust |
|---|---|---|
| You, on the real side | Everything: mapping, pseudonym store, real files, real databases | Trusted |
| shadowmap (real-side commands, GUI) | Everything you give it | Trusted: runs in your own terminal, never from inside the agent |
| The coding agent and its tools | The workspace only | **Untrusted**: it may write anything into the workspace, try to read outside it, or try to reach the network |
| The model provider (the agent's API) | What the agent sends: workspace content and the agent's own reasoning | **Untrusted**: assume everything the agent reads is sent to it, logged and kept |
| Reviewers of the translated result | Real SQL written back to your project | As trusted as anyone who reads your repository |

## What is hidden

- **Names.** Every table, column, schema, collection, field, dbt model and source gets a fake name. Aliases
  and CTE names that look like real names are renamed too.
- **Categorical values.** Values listed in the mapping (`values: real -> fake`) are replaced in filters,
  inserts and CASE results.
- **Numbers compared to data** (`mask_numbers`, on by default). A threshold such as `amount > 1500` becomes a
  fake number between 100,000,000 and 999,999,999 with the same number of decimals. Order and magnitude are
  not kept, so a masked threshold says nothing about the data. Numbers in `safe_literals` are kept.
- **Data.** The workspace database (`shadow.duckdb`) holds synthetic rows drawn from the mapping's rules and the
  seed. No real row is copied, sampled or summarised into it.
- **Environment.** Variables listed in the mapping get mock values in the workspace `.env`. The real values
  are checked against every output sent to the agent.
- **Comments.** SQL comments are free text: they never cross from the real side to the agent.
- **Private files.** The mapping and the pseudonym store never sit inside a workspace. The sandbox refuses a
  mount that would expose the private directory.

Every output meant for the agent passes through `LeakGuard`, which refuses it if a real name, a real value or a
real secret appears in it (see [architecture.md](architecture.md#two-guards-two-jobs)). Error messages the
agent can see never quote a real name or value.

## What is not hidden

The agent, and so the model provider, can learn:

- **The structure of the schema.** The number of tables, columns per table, column types, keys, foreign keys,
  nullability and nesting depth of documents.
- **The logic of the queries.** Joins, filters, aggregations, window functions, CTE layout and the business rules
  they express ("a row is dropped when column c07 equals a given value").
- **The size of the problem.** The number of queries, their length and how they depend on each other
  (lineage).
- **Non-data constants.** `LIMIT`, `OFFSET`, date units, function names and numbers not compared to data, or
  all numbers when `mask_numbers` is off.
- **Free-text values not declared in `values`.** A string literal compared to a column with no mapped values
  gets a fake value, but the agent knows a value exists there.
- **Fake names chosen badly.** shadowmap cannot tell that a fake name you typed (`patient_hiv_status`) reveals
  what it hides. Choose neutral names on the Mapping page.
- **What the synthetic data rules say.** Ranges, distributions and regexes in the mapping end up in the
  workspace data. The draft takes numeric bounds from the real DDL's `CHECK` constraints (`amount BETWEEN 0 AND
  5000` gives min 0, max 5000): edit them if the bounds are confidential. Use plausible bounds, not real
  statistics.

Someone who knows the domain may recognise a well-known schema from its shape alone. If the shape itself is
confidential, shadowmap is not enough.

## Assumptions

shadowmap protects the boundary only if these hold:

1. **The agent runs in the sandbox.** `shadowmap agent` uses bubblewrap: only the workspace, system
   directories and the agent's own home are mounted, the environment is cleared, and the network goes through
   an allowlist proxy that reaches only the hosts you list. An agent started outside it can read your whole
   home.
2. **Real-side commands run outside the agent.** `generate`, `reverse`, `review --apply` and the GUI read the
   real side. Run them in your own terminal or from the menu, never as a tool of the agent.
3. **The machine is yours.** shadowmap does not protect against another user or malware on the same machine.
   The GUI listens on localhost only, with a token, a Host check and a strict CSP.
4. **The workspace is hostile.** The agent may write anything into it, including `shadow.duckdb` and
   `manifest.json`. Real-side commands treat what they read back as untrusted input.
5. **Linux with bubblewrap and socat.** On other systems there is no sandbox; `shadowmap doctor` reports it.
   Before Linux 6.2, or with `legacy_tiocsti` on, a sandboxed process may type into the parent terminal.
6. **Unsupported SQL is refused.** A construct the translator does not handle raises an error rather than
   passing through untranslated. Each refusal is a gap in what the agent can work on, never a leak.

## What shadowmap does not protect against

- A model provider that keeps and analyses everything it receives: it gets everything listed under
  "What is not hidden".
- Correlation across sessions: the same mapping and seed give the same fake names, so one provider sees the
  same structure every time.
- A real name or value you type yourself into the workspace, a prompt or a fake name.
- Real-side bugs in your translated SQL: `review` checks it against the synthetic data and the contracts, not
  against your real data. Read the diff before **Apply**.

## Reporting

Report a leak (a real name, value or secret reaching the agent side) as a GitHub issue. Do not paste it with
real names: give the fake query and the shape of the construct.
