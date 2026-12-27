# Hook conventions

Conventions for changing the installed home tree's programs and data: runtime state, the event stream, driver role reports, hook scripts, shell scripts, settings and Markdown, plus test rules that bind shipped code. The LangGraph driver owns topic-level scripted flow; hooks own registered event handling, guards, and records.

The checkers that enforce them are `hooks/tools/conformance.py`, `hooks/tools/config-inventory.py` and the generator `hooks/tools/new-artifact.py`; they ship with this tree. The harness test suite is not included in the public distribution.

What the Check column names:

- **conformance**: `conformance.py` (static, file:line per violation). A rule listed in `config/registry/rules.json` `forbidden_rules` allows no violation at all.
- **inventory**: `config-inventory.py` (settings reads, env variables, fallbacks, copied numbers, missing paths). A category listed in `config/registry/path-refs.json` `forbidden_categories` allows no entry.
- **runtime**: a shared helper refuses the violation when it happens (`statefile.py`, `eventlog.py`, `hookio.py`, `report_header.py`, `clock.py`).
- **generator**: `new-artifact.py` writes new hooks, state kinds and events that already comply.
- **test**: covered by the harness test suite.
- **reviewed**: not statically checkable; code review checks it.

New code follows every rule.

## State files

| Id | Rule | Check |
|---|---|---|
| S1 | All runtime state lives in `<checkout>/.hook-only/<component>/`. The only exception: a kind registered with `"location": "home"` is home-level state no checkout owns; it lives in `<home>/state/<component>/` (`statefile.homeStateDir`: the home root of the tree, `hooks/lib/homepath.py`; no variable moves it: tests replace `statefile.homeStateDir`, or run a copy of the tree) and is written and read with root `None`, under the same atomic write, schema and lock rules (S5, S7, S9); never strict. | runtime (`statefile.pathOf` refuses a checkout root for a home kind and none for a checkout kind; `statefile.kind` refuses another location); generator (`--location home`) |
| S2 | State paths come only from `hookonly.py` (`stateDir`) or `statefile.pathOf`; no other file spells the state directory's name. | conformance |
| S3 | File names: current state `<id>.json`, history `log.jsonl`, lock `<locked file>.lock`; no dot-prefixed files. | generator; reviewed |
| S4 | New state is JSON (one object) or JSON lines (one object per line); no new plain-text state files. | runtime (`statefile`) |
| S5 | Every JSON object and every JSONL line carries `"schema": <int>`. A reader treats an unknown version as absent; a gate reading it refuses. | conformance; runtime |
| S6 | Keys are snake_case. Content kept verbatim from outside (a `claude -p` result) goes in a `raw` sub-object or its own file. | reviewed |
| S7 | JSON is written only through `statefile.writeJson` (temporary file in the same directory, then `os.replace`) and appended only through `statefile.appendJsonl` (one write per line). | conformance; runtime |
| S8 | Every state kind is registered in `config/registry/state-registry.json`: component, file pattern, format, schema, one writer, retention, and `"location": "home"` for a home-level kind (S1). | runtime (`statefile.kind`); generator |
| S9 | A file with more than one writer is marked in the registry (`"multi_writer": true`, `"lock"`: its file pattern plus `.lock`; every kind states `multi_writer`) and each read-modify-write holds that lock (`statefile.locked`, `fcntl.flock`). | runtime (`statefile.kind` checks the flags, `statefile.lockPath` refuses a lock for a single-writer kind); generator (`--multi-writer`); reviewed (every writer takes the lock) |
| S10 | Retention is declared only in the registry (`until-archive`, `days:<settings key>`, `replaced`: one file every write replaces); the values live in config. | reviewed |
| S11 | `hook-read-only/` holds only state an agent must not see (registry `strict: true`). | runtime (`statefile.pathOf`) |

## Event stream

| Id | Rule | Check |
|---|---|---|
| E1 | An event is a fact that happened and won't change; current state is never written as an event, nor the other way round. | reviewed |
| E2 | One stream per checkout, `.hook-only/events/log.jsonl`. Every line: `schema`, `t`, `event`, `source` (the component that wrote it), when known `topic`, `run`, `agent_id`, `agent_type`, `session_id`; everything else in `data`. | runtime (`eventlog`) |
| E3 | Event names are kebab-case `<noun>-<past participle>` (`run-ended`, `hook-failed`); a Claude Code event name goes in `data`. | runtime; generator |
| E4 | Only names registered in `config/registry/events.json`, with their required `data` keys, are written. | runtime; generator |
| E5 | No other stream file is added: events go into this one. | reviewed |
| E6 | Rotation is by size, the limits in config. | reviewed |
| E7 | No new plain-text log for people; render one from the stream when needed. | reviewed |
| E8 | A failed event write never blocks the action; it reaches the person once (H10). | runtime (`hookio` record policy) |

## Agent reports

| Id | Rule | Check |
|---|---|---|
| R1 | Every role response consumed by a program carries a validated header in its configured output form: text-output roles start the result with contiguous `KEY: value` lines; driver roles with a configured report schema return a JSON object in `structured_output`, validated against that schema. Missing or invalid headers fail closed. Hook-side text-reader requirements are in R4. | runtime (`report_header` for hook text); driver adapter/schema validation; reviewed |
| R2 | Keys are upper-case kebab (`STATUS`, `FIX-QA`); values are closed upper-case enums declared per role, case-sensitive. | conformance (report headers and declared enums) |
| R3 | Every driver role whose response is consumed has an entry in `report-schema.json`. | reviewed |
| R4 | Hook-side code that needs a header value uses `report_header.value`; hook conformance rejects local regex or `startswith` parsing. The retired hook-side report parser and its legacy schema are archived outside the installed source; active hook tests do not exercise that helper. `test_hook_entries.py` checks driver role names against the active `hooks/lib/report-schema.json`. The driver parses text headers with `driver.adapter.parseHeader`; for roles with structured output, `driver.report_json_schema` builds and validates the per-role JSON Schema. Keep these paths distinct; missing or invalid values fail closed. | conformance (hook readers); driver adapter/schema validation; reviewed (legacy helper) |
| R5 | Each consumed role response is checked against its schema at the driver boundary. | reviewed |
| R6 | Conclusions written into state use the schema's words (not translated to `passed`/`failed`) and carry `schema`. | reviewed |
| R7 | Agent definitions show the report template the schema generates, not a hand-written field list. | reviewed |

## Hook scripts (Python)

| Id | Rule | Check |
|---|---|---|
| H1 | Entry points are kebab-case with at least two words (`some-guard.py`); importable modules are snake_case. An entry point is never imported. | generator; reviewed |
| H2 | Style: tabs (`ruff.toml`), camelCase functions and variables, UPPER_SNAKE constants. | conformance (tabs: once per file; function names: once per function) |
| H3 | The docstring starts `<Event>(<matcher>) [<who>]: <what it guarantees>`, then `Reads:`, `Writes:`, `Output:`, `Fails: open\|closed`, a dash and the reason, and `Kind: rule\|flow\|mixed`, a dash and the reason (H14). | conformance (`Fails:` line); generator |
| H4 | Input only through `hookio.read` / `hookio.run`: stdin read once; the checkout is `CLAUDE_PROJECT_DIR` (missing = error, never the input's `cwd`); role from one signal each. | generator; reviewed |
| H5 | Settings only through `homeconfig`; no numeric defaults in code. | inventory (`fallback`, `literal`) |
| H6 | Output only through `hookio.refuse`, `hookio.context`, `hookio.warnUser`: exit 0 and the official JSON for the event; one channel per hook. | generator; reviewed |
| H7 | Messages start with `<hook name>: `. | runtime (`hookio`); reviewed |
| H8 | Exit 2 only from the shared runners (`hookio.run`, `hookrun.py`) on the fail-closed path; hooks never `sys.exit(1)` or `sys.exit(2)` themselves. | reviewed |
| H9 | Guard hooks fail closed: `hookio.run(policy="guard")` refuses on any exception, and settings give them `onFailure: "block"` where it has an effect (not on Stop, SubagentStop or async hooks). On Stop and SubagentStop a refusal keeps the agent working, so a crash blocks at most once per distinct error per agent or session; the same crash again lets the stop through with a `systemMessage` and a `hook-failed` event. | runtime (`hookio`); generator (settings fragment); reviewed |
| H10 | Record-keeping hooks (cost, progress, session logs) fail open but visibly: the person sees each distinct error once (`systemMessage`) and a `hook-failed` event is written; never only stderr. | runtime (`hookio` record policy) |
| H11 | Command-line tools use argparse; exit 0 success, 1 failure, 2 usage error. | reviewed |
| H13 | Layout: `hooks/` holds `hook-entry.py`, `RULES.md`, `ruff.toml`, the test directory and the role directories of `lib/homepath.py` (`lib`, `guards`, `gates`, `budget`, `worker`, `tools`); a file name is used once across the role directories, and a Python module name once across them, `scripts/` and `config/`. A program that imports a home module from another directory puts `hooks/lib` on `sys.path` (one line, relative to its own realpath) and imports `homepath`, which adds the role directories, `scripts/` and `config/`; no other `sys.path` line. The only exception is a program under `skills/` or `scripts/`: a sandboxed session runs it and `hooks/` is closed there, so it never puts a `hooks/` directory on `sys.path` or imports `homepath`. It may have only these lines, each its own line relative to its own realpath, and each only when it imports a module from that directory: `config/`, `scripts/`, and its own directory. | test (what `hooks/` holds, the unique names, and that the `sys.path` lines of each program under `hooks/`, `skills/` and `scripts/` find the home modules it imports); inventory (`missing_ref`); reviewed (no other `sys.path` line) |
| H14 | Every hook states its kind on its own docstring line: `Kind: rule — <why>`, `Kind: flow — <why>` or `Kind: mixed — <why>`. `rule`: the hook stands above the agent (a guard, gate, refusal, record or display). `flow`: the hook acts in place of the agent (runs steps, merges, suites, tools) and so may run code the agent wrote. `mixed`: a file that does both; it is a defect, and only a file listed in `config/registry/rules.json` `mixed_hooks` may state it. The rule covers every file H3 covers (`hooks/tools/` aside) and every file `hooks/lib/hook_entries.py` registers, module steps included. | conformance (the line, its word, `mixed` against the list, a listed file that is not a hook file or not `mixed`); generator (`--kind`); reviewed (that the kind is the right one) |
| H15 | A module `config/registry/rules.json` `pure_modules` lists holds pure decisions: plain data in, plain data out. It imports only the modules `pure_allowed_imports` names and the other listed modules (never a relative import; an import inside a function counts), and refers to no builtin `pure_banned_builtins` names (any reference, so an alias is caught too). A listed file that is missing, unreadable or unparsable is a finding; it is parsed, never imported. A module joins the list; none leaves it to pass. Only a root that has `hooks/lib/hook_entries.py` is asked for the listed files. A listed module's file name allows an import of that name, so a library module with the same name is allowed with it. The check does not see the same things reached through attributes (a dunder attribute, a module an allowed module holds as a name), a change to the data passed in, or a decision that is in a module outside the list. | conformance; reviewed (what belongs in a listed module, that the list only grows, roundabout code) |

## Shell scripts

| Id | Rule | Check |
|---|---|---|
| SH1 | Shell only for starting processes (`exec`, process groups, traps) and short git sequences; JSON, branching logic and state belong in Python; do not retain shell implementations of retired worker orchestration. | reviewed |
| SH2 | `#!/usr/bin/env bash` and `set -euo pipefail`; a script that must record a result on failure uses `trap ... EXIT`, not a missing `-e`. | conformance |
| SH3 | `fail()` prints `FAIL: <message>` to stderr and exits 1; usage errors exit 2; success prints nothing to stderr. | reviewed |
| SH4 | A script finds itself with `readlink -f "$0"`; settings only through `homeconfig.py get` / `env`. | inventory (`fallback`, `missing_ref`) |
| SH5 | Variables quoted; shellcheck clean. | reviewed (run shellcheck where available) |
| SH6 | Called as `bash <path>`, never through the executable bit. | reviewed |

## Settings JSON

| Id | Rule | Check |
|---|---|---|
| C1 | One top-level `_comment` per file (purpose, readers, whether `local.json` may override it); a key's note is `_note_<key>` next to it (a section's note in `home.json` is `_note_<section>`); no other `_` keys. | conformance |
| C2 | Keys are snake_case, except value-as-key tables (agent names, model ids, variable names, event and kind names), which the `_comment` says. | reviewed |
| C3 | A numeric value's key ends in its unit (`_seconds`, `_minutes`, `_usd`, `_pct`, `_chars`, `_kb`, `_factor`, `_count`, ...); a limit is `<thing>_max[_<unit>]`. The list is `unit_suffixes` in `config/registry/rules.json`; a value-as-key table (agent names, model ids) takes its unit from the table's key (`fallback_minutes`); a number without a unit (a version, a quantile) is listed in `unitless_keys`. A renamed key name in `local.json`, repo-level settings is an error naming the new one. | conformance (`config/*.json`, `config/registry/*.json`) |
| C4 | Numeric defaults only in `config/home.json`, env defaults only in `config/registry/env.json`; no fallback in code. | inventory |
| C5 | Repo-level settings templates live in `templates/` under the same key rules. | reviewed |
| C6 | A new value goes into a section of `config/home.json` (a new area: a new section in `homeconfig.SECTIONS`), never a file of its own; a new registry is `config/registry/<name>.json` in `homeconfig.REGISTRIES`. | inventory (`config_ref`); test |

## Markdown

| Id | Rule | Check |
|---|---|---|
| M1 | Every exported file is English: text for models (skills, playbooks, operations, agents, prompt templates) and for people (README.md, CLAUDE.md, comments, messages). Exceptions: README.zh-TW.md, the Chinese translation of README.md, changed together with it; the zh-TW status texts in config/home.json; a Chinese heading or marker that a program accepts beside its English name. Text a flow writes for the user at run time is in the user's preferred language (global CLAUDE.md "Communication"; the person states it in their own `~/.claude/rules/` file); a section shown verbatim to the person is marked in the file. | reviewed |
| M2 | A SKILL.md has `name` and `description` frontmatter and starts its body with `# <Title>`. | conformance |
| M3 | An agent has `name`, `description`, `model`, `effort`, `maxTurns`, `tools` frontmatter and no `hooks`: its hooks are steps of hooks/lib/hook_entries.py filtered by `agent_type`; every consumed driver role is represented in the report schema. | conformance (fields); test (no frontmatter hooks, report roles, agent files) |
| M4 | References: a backticked file name inside one skill, "skill `name`" across skills, markdown links between docs; every referenced path exists. | inventory (`missing_ref`) |
| M5 | Rules and reference files live next to what they govern (this file next to the generator). | reviewed |
| M6 | Rule text states rules, not incidents. | reviewed |

## Tests

These conventions apply to the internal hook and driver test suites.

| Id | Rule | Check |
|---|---|---|
| T2 | A test never depends on the person's own configuration: the suite's conftest removes the caller's session, worker and git variables, points git at an empty global configuration, and replaces the home's config and state directories with scratch copies. | conformance (the conftest sets `HOME`); test |
| T3 | Code under test is loaded from the tree under test only, never from the real home hooks directory. | conformance |
| T4 | Shared helpers live in conftest or a helpers module; test modules don't import each other. | conformance |
| T6 | No network: git remotes are local bare repositories, and the suite's conftest refuses every socket connect outside `AF_UNIX`, naming this rule. | runtime (conftest); test |
| T7 | No recursion: the suite claims `CLAUDE_HOME_SUITE`, and a session that finds it held by another stops before collecting; only a pytest-xdist worker of the holder joins. No test runs the suite or a tool that runs it; nested pytest runs only on fixture repositories in a temporary directory. | runtime (conftest); test |
| T8 | Every documented run command is wrapped: `bash -c 'ulimit -u <n>; ulimit -d <kb>; exec ...'`. A full-suite run is parallel: `-n` from `hooks/tools/suite-workers.py` and `--max-worker-restart 0` (`hooks/lib/suite_command.py`). | reviewed; test |
| T9 | Every hook and every module has a test; a state format's writer and readers share one fixture. | test (hooks); reviewed |
| T10 | The expensive old-vs-new comparison tests are skipped by default: run them, with `HOME_SUITE_HEAVY_COMPARISONS=run` set for the suite, when changing the decision code they compare. | runtime (the skip; an unregistered value is refused); reviewed (running them) |
| T11 | A test reads the tree's `settings.json` only through `config_fixtures.coreSettingsPath()` or `coreSettings()`. An installed home's file may be the person's own, so these skip unless the file is committed and unchanged. | test |
| T12 | A test that needs a property of its environment says so with `@pytest.mark.requires_env("<fact>")`; the facts and their probes are in `tests/env_facts.py`. The skip reason names the fact, and the run's summary counts the skips per fact. A new condition is a new fact, never a new in-test skip. A fact describes something the code under test cannot provide, never a limit it must handle. | runtime (conftest); test |
| T13 | The suite has three shapes (`hooks/tools/run-suite.py --shape`): `tree` (all of it, from the tree), `overlay` (the tests that need neither the repository's own files nor its `settings.json`, from a copy laid out as an installed home) and `core` (the rest: marks `core_repo` and `home_settings`). The default profile, `strict`, gives the suite an allow-listed environment and an empty `HOME`. | test |
| T14 | A test waits for a signal, never for a window. A fixed wait is registered with its class and reason in `tests/wait_register.json`; an unregistered one and a stale entry both fail. | test |

## Cross-cutting

| Id | Rule | Check |
|---|---|---|
| X1 | Stored time is local ISO 8601 with the UTC offset, to the second (shell `date -Is`); keys `t` (events) or `<verb>_at` (state). No stored epoch; epoch only for computing a duration. | conformance; runtime (`statefile`) |
| X2 | Time comes from `clock.now()` / `clock.isoNow()`, which tests replace (`clock.useSource`). | conformance (part of X1); reviewed |
| X3 | The checkout is `CLAUDE_PROJECT_DIR`; the main checkout is the parent of git's common dir (`hookio.Hook.mainRoot`); worktrees are found with `git worktree list`; never the input's `cwd`. | generator; reviewed |
| X4 | Environment variables are read through `homeconfig.env` and registered in `config/registry/env.json`. | inventory (`env_read`, registry tests) |
| X5 | Id keys are `topic`, `run`, `agent_id`, `agent_type`, `session_id`, `fingerprint`; no synonyms (`n`, `id`). | runtime (`eventlog` ids); reviewed |
| X6 | Text for people is rendered from structured state, never parsed back. | reviewed |
| X7 | A command a gate starts holds the processes it starts in the suite ledger: it goes through `qg_common.workerGrant` (`{workers}` is the grant, a fixed `-n N` is waited for and held, no `-n` is one process left to `runCommand`; only a pytest command is read, a command with no `pytest` token is one process and never counted); a grant that can't be made refuses the command (`GrantFailed`), and the wait is bounded by the gate's deadline (`qg_common.waitBound`). | test; reviewed |

## Adding things

- A hook: a step of an entry in `hooks/lib/hook_entries.py` (a snake_case module with a `check(data)`-style function). A new registration: add it to `hook_entries.py` and to the `hooks` of settings.json by hand; `hooks/tools/hook-entries.py --check-settings` checks the two agree and every timeout is at least its ceiling. A program of its own (a long gate or retained command bridge): `python3 hooks/tools/new-artifact.py hook <name> --role guards|gates|budget|worker --event <Event> [--matcher <m>] --policy guard|record --kind rule|flow`, then a registration in `hook_entries.py` and fill in the test.
- A state kind: `python3 hooks/tools/new-artifact.py state <kind> --component <dir> --format json|jsonl --writer <file> [--multi-writer]`.
- An event: `python3 hooks/tools/new-artifact.py event <name> --data <key,key>`.
