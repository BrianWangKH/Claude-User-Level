---
name: clean-code
description: Code-quality rules that need judgement (names, one job per function, duplication, dead code, comments, error handling, change scope, allow-lists, unsure is not a pass). The developer and qa write to them and the code reviewer checks against them, citing the rule id. Numeric limits and formatting are enforced by crap-gate, lint-gate and the project's formatter, not here. Preloaded by developer, qa and code-reviewer.
user-invocable: false
---

# Clean code

Complexity numbers (CCN, and WMC per class) belong to lint-gate and CRAP and unexecuted lines to crap-gate, formatting to the project's formatter and linter, and function length, parameter count, a block of copied lines and an unused import on an added line (a language whose profile has `import_names`, e.g. python) to lint-gate: don't restate or second-guess them. These rules cover what a tool can't judge. Project `CLAUDE.md` `Conventions` and the plan win over this file.

| Id | Rule |
|---|---|
| C1 | **Names say what, in the domain's words.** A reader knows what a value holds or a function returns without reading its body. No abbreviations except the domain's own (e.g. `rpm`, `ttl`); booleans read as predicates (`is_listed`, `has_report`). |
| C2 | **One function, one job.** If the honest name needs "and", split it. Keep one level of abstraction per function: orchestration calls helpers, helpers do the detail. |
| C3 | **One rule, one place.** The same business rule or formula in two places becomes one function or constant. Extract it at its second use, not before: a single use stays inline. A block of copied lines is lint-gate's; this rule keeps the same business rule written twice in different words. |
| C4 | **No dead code.** No unused imports (the reviewer skips the ones lint-gate reports, on a line the change added in a language whose profile has `import_names`, and still reports the rest: other languages, and an old import whose last use the change deleted), unused parameters, variables or branches, no commented-out code, no "just in case" options nobody passes. |
| C5 | **Comments say why, not what.** Explain a non-obvious reason, a source (doc link, standard) or a trade-off. No comment that restates the code; no `TODO` without a matching line in the project's TODO. |
| C6 | **Errors are loud.** Never swallow an error: no bare or broad catch that hides a failure, no empty handler, no default returned after a failure, no silent default that turns missing data into a plausible number (a wrong number someone trusts is worse than a crash). Validate at the boundary where data enters; the core trusts its inputs. |
| C7 | **Pure core, effects at the edge.** Calculations take values and return values; I/O, clock, randomness and config loading sit at the edge and are passed in (global `CLAUDE.md` "Principles"). |
| C8 | **Explicit boundaries.** Public functions and module interfaces have type annotations and say their units (seconds vs. milliseconds, USD vs. cents). |
| C9 | **Change only what was asked.** Follow the file's existing patterns; no unrelated renames, reformatting or refactors in the diff, and no extra options, features or hooks the request didn't ask for. A refactor that the task really needs is mentioned in the report. |
| C10 | **Allow-list over block-list.** Accept only the inputs and states the code knows and refuse everything else. A block-list lets the unknown case through. |
| C11 | **Unsure is not a pass.** A check whose result is unknown, missing or unreadable is a failure or an explicit "unknown", never a success. |
| C12 | **Values come from config.** Numbers, names and texts that tune behaviour live in config or resources, not in code. The current time is passed in (C7). |

## Developer

Apply the rules while writing; they never justify changing a test or skipping a plan rule. If a rule conflicts with the plan or the existing code's pattern, follow the plan or pattern and mention it in the report in one line.

## QA

Apply the same rules to test code. A test helper that repeats a fixture's logic follows C3 at its second use.

## Code reviewer

A quality finding cites the rule (`C3`) with `file:line` and a concrete change. C6 findings that can produce a wrong number count as correctness, not style. Everything else is a quality finding; the flow judge decides must-fix vs follow-up. Don't report what crap-gate, lint-gate or the linter already reports: function length, parameter count, a block of copied lines, an unused import on an added line of a language lint-gate covers.
