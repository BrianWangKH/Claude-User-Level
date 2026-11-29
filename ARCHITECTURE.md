# Architecture

How this configuration turns Claude Code into a small, test-first development team, and why its rules hold even when a model would rather skip them. For usage, see the [README](README.md). For the conventions to follow when changing a hook, see [hooks/RULES.md](hooks/RULES.md).

Contents: [Problem](#problem) | [Principles](#principles) | [Architecture](#architecture-overview) | [Components](#components) | [Trust boundaries](#trust-boundaries) | [Limitations](#limitations) | [Extending](#extending)

## Problem

A coding agent left to itself can skip tests, grade its own work, drift from the plan, overspend, and touch files outside its job. Instructions in a prompt do not fix this: an agent can be talked out of them, and a rule that only exists as text has no owner when it is broken.

This design assumes the model is useful but not trustworthy as an auditor of itself. It therefore splits the work between roles, and moves every rule that must always hold out of the prompt and into code that the model cannot edit or argue with.

## Principles

1. **Enforce, do not request.** A rule that must always hold is a hook, a sandbox setting or a permission setting. Text (skills, agent prompts) explains the rule and carries judgement; it is never the only guard. See [CLAUDE.md](CLAUDE.md).
2. **Facts come from hooks, not from reports.** What a gate, a merge or a verdict rests on is something a hook recorded or git shows, never an agent's account of what it did.
3. **One job per role.** Planning, writing tests, writing code and reviewing are different agents with different tools and different writable paths.
4. **Check after the fact where interception is leaky.** Instead of trying to block every way an agent could change a file, compare the repository before and after the agent ran.
5. **Guards fail closed, records fail visibly.** A guard that crashes refuses the action. A record-keeping hook that crashes lets the work go on but tells the person, once, and writes an event.
6. **One writer, one source of truth.** Run state, configuration, state files and the event stream each have a single writer and a single reader function.
7. **Principles at every decision.** Planning, design and review roles run a written checklist at each decision and print it, so a skipped item is visible.
8. **Values live in configuration.** Limits, thresholds and paths are config, not code.

## Architecture overview

```
 you
  |  /repo-plan: plan, estimate, real-data checks
  v
 planning session (main checkout)
  |  hand-off: plan + verify spec stay in the main checkout, out of the worker's reach
  |  wt queue / wt launch (answered by a hook)
  v
 worker run, in its own git worktree ----------------------------------+
  |  orchestrator                                                       |
  |    qa-planner -> spec-reviewer -> qa -> developer -> code-reviewer  |
  |                                                                     |
  |  every tool call, hand-back and commit passes the hook layer:       |
  |    guards (scope, plan access, budget, report format)               |
  |    agent-guard (before/after snapshot of the repository)            |
  |    gates (static, CRAP + coverage, mutation) in a bwrap sandbox     |
  +---------------------------------------------------------------------+
  |  run ends with STATUS: done
  v
 wrap-up steps (each recorded in the run state, safe to repeat)
  verify.py (real data)  ->  verifier agent  ->  auto-merge (local mode)
  v
 local main branch   (PR mode: you open the pull request)
```

The model chooses what to do; it does not choose which checks apply. Every box that decides something is a hook or a recorded fact, not a prompt.

## Components

### Roles and agents

The planning session discusses and writes plans and never develops. A worker session, the orchestrator, builds one planned topic in a dedicated git worktree and dispatches subagents. Each subagent's model, tools and preloaded skills are fixed in its definition file, for example [code-reviewer](agents/code-reviewer.md), [developer](agents/developer.md) and [qa](agents/qa.md).

- Planning: [skills/repo-plan](skills/repo-plan/SKILL.md).
- Building: [skills/feature-flow](skills/feature-flow/SKILL.md), with one step file per work class.
- Entry and routing for a session: [skills/route](skills/route/SKILL.md).
- Shared agent rules (budget, asking for help, report format): [skills/agent-common](skills/agent-common/SKILL.md).

### Test-first flow

A test planner and a spec reviewer settle the test plan; QA writes the tests; a developer implements until they pass; a code reviewer reviews. Tests and implementation are written by different agents, and the developer is not allowed to change tests. The first commit of tests must fail for the right reason (missing implementation, not a syntax error), and an implementation commit must leave the suite green; both are checked by the commit gate, not by the orchestrator's report. A scripted variant lets a hook, not the orchestrator, decide the next step.

See [test-first.md](skills/feature-flow/test-first.md), [scripted.md](skills/feature-flow/scripted.md), [crap-gate](hooks/gates/crap-gate.py) and [flow-next](hooks/worker/flow-next.py).

### Hook layer

Every hook event goes through one entry point, [hook-entry.py](hooks/hook-entry.py), which runs a fixed, ordered list of steps per event from [hook_entries.py](hooks/lib/hook_entries.py). On a tool call, the first step that denies ends the entry, so later steps and their side effects never happen for a denied call. Each step is either a guard or a record step. The registrations in `settings.json` are checked against that table by [hook-entries.py](hooks/tools/hook-entries.py).

The failure policy lives in one module, [hookio.py](hooks/lib/hookio.py): a guard that raises refuses the action; on events where a refusal would trap an agent (Stop, SubagentStop) it blocks once per distinct error and then lets the stop through with a visible message; a record hook never blocks. Settings add `onFailure: "block"` for failures a hook cannot catch itself, such as a crash before it starts.

### After-the-fact comparison (agent-guard)

[agent_guard.py](hooks/guards/agent_guard.py) takes a snapshot of the checkout when a subagent starts and compares it when the subagent stops. It does not try to intercept edits, so a change made through git, a script, `python -c` or an alias is caught the same way.

- A reviewer must leave every ref and file unchanged.
- A developer must leave refs and the test paths unchanged.
- QA may change only the test paths.

The protected paths come from the repository's `guard-paths.json` as committed at the diff base ([template](templates/guard-paths.json)), so neither the agent nor anyone earlier on the branch can loosen them. A violation becomes an alert; after an alert, every agent dispatch, commit and merge is refused until a person decides. Moves of other branches that parallel workers explain (recorded in hook-only state the agents cannot write) are not blamed on the agent.

### Plan-blind review

The code reviewer judges the diff and the committed repository, never the plan, so it cannot be steered by the author's intent. [plan_guard.py](hooks/guards/plan_guard.py) denies the reviewer and the verifier any read of `plans/`. [dispatch_guard.py](hooks/guards/dispatch_guard.py) replaces whatever prompt the orchestrator wrote for a code reviewer with a fixed review prompt. A reviewer's verdict counts only if it is a valid report header recorded by agent-guard; the automatic merge reads that record and never the orchestrator's summary. Later review rounds resume the same reviewer. A fresh reviewer every round is available as [blind-review](skills/blind-review/SKILL.md).

### Quality gates

Three gates judge only the functions and lines a change touches:

- [static-gate](hooks/gates/static-gate.py): complexity (CCN, and WMC per class), function length, parameters, nesting, copied blocks and unused imports, judged in seconds with one engine for every language.
- [crap-gate](hooks/gates/crap-gate.py): complexity against coverage (CRAP), and changed lines that no test executes.
- [mutation](hooks/gates/mutation.py): a scan that starts in the background when the reviewer starts, runs mutants of the changed lines, and holds the reviewer's hand-back until it is done, so the reviewer receives the survivors to judge.

A gate that fails sends the hand-back back to the same agent; after a configured number of blocks it raises an agent-guard alert and a person decides. Gate commands run in a bubblewrap sandbox: read-only root, no network, and if no usable sandbox exists the command does not run at all (see [qg_common.py](hooks/lib/qg_common.py)). Limits and languages are in `config/home.json`, and a repository can add its own in `.claude/quality-gates.json` ([template](templates/quality-gates.json)).

### Reports as data

Every role that reports to a program starts its message with a header (`STATUS`, `VERDICT`, ...) whose keys and values are closed enumerations declared in [report-schema.json](hooks/lib/report-schema.json). [report_check.py](hooks/guards/report_check.py) refuses a hand-back with a missing or invalid header and returns the problems with the role's template, so the same agent fixes it at once. A missing or unknown value is a refusal, never a pass. After a bounded number of refusals the hand-back goes through and the flow stops for a person, so a confused agent cannot loop forever.

### Budgets

Every dispatch of a budgeted agent must carry a budget line; [dispatch_guard.py](hooks/guards/dispatch_guard.py) adds one from the history model when the orchestrator gives only an estimate, and denies a dispatch with none. [subagent_budget.py](hooks/budget/subagent_budget.py) denies a subagent's tool calls once it has used a configured multiple of its budget. In a headless worker, a dispatch must also fit what is left of the run, and [worker_budget.py](hooks/budget/worker_budget.py) stops every tool call when the run's time estimate is used up, so the run ends `STATUS: blocked` instead of being cut off. Automatic resumes are decided by hooks from records agents cannot write.

### Suite ledger and cgroup guard

Test suites started at the same time, by gates, workers or people, share one machine-wide ledger ([suite_ledger.py](hooks/lib/suite_ledger.py)). It grants each suite a worker count that fits the free memory and CPUs, holds it under a kernel lock for the suite's life, and drops it when the process dies. [cgroup_guard.py](hooks/lib/cgroup_guard.py) can additionally run gate commands inside a systemd user scope with CPU and memory limits; when the machine cannot enforce them it says so once instead of silently running without. The cgroup is a resource guard, not a security boundary. The launcher is [run-suite.py](hooks/tools/run-suite.py).

### Principles checklists

The decision principles are written as checklists in [principles](skills/principles/SKILL.md), with one branch per role: [manager](skills/principles-manager/SKILL.md), [builder](skills/principles-builder/SKILL.md), [reviewer](skills/principles-reviewer/SKILL.md) and [qa-planner](skills/principles-qa-planner/SKILL.md). Subagents preload their branches through their definition files. A SessionStart hook ([principles_context.py](hooks/guards/principles_context.py)) puts the checklists into the main session on startup, resume, clear and compact, and says so visibly if a file cannot be read.

### Run state and one verdict

What a worker run is doing is answered by one read-only function, `status()` in [runstate.py](hooks/lib/runstate.py), which depends only on recorded files. Every decision that is irreversible or reaches outside (merging, removing a worktree, starting a verifier, automatic resumes) reads that state. Each wrap-up step marks itself in the run record and can be repeated; a step that left no outcome is closed by [run-steps.py](hooks/worker/run-steps.py). Text for people is rendered from the state, for example by [run-result.py](skills/repo-plan/run-result.py), and is never parsed back. A headless turn may only end on a `STATUS` or `PHASE` line and never while work is still running ([worker-stop.py](hooks/worker/worker-stop.py)).

### Real-data verification

Tests run on fixtures; the real data lives where the worker cannot read. At hand-off the planning session writes a verification spec into the main checkout (template: [verify.json](templates/verify.json)), where the worker cannot loosen its own acceptance test. Two layers follow a finished run:

- [verify.py](hooks/gates/verify.py) runs the spec's commands in the sandbox against a copy of the data and judges exit codes, output text, reproducible output and error paths that must not write.
- [verifier.py](hooks/gates/verifier.py) starts the [verifier](agents/verifier.md) agent in a new headless session ([verify-topic](skills/verify-topic/SKILL.md)). It judges every rule of the plan as the person approved it (a copy taken when the run was started, not the worktree's file) and cannot read `plans/`.

### Merge gate

In local mode, [auto-merge.py](hooks/worker/auto-merge.py) merges the finished branch only when every condition is a fact that hooks recorded or git shows:

- the run ended `done`, with no alert pending;
- the repository has quality gates, the main checkout has not been moved by anything but earlier automatic merges, and the branch contains it;
- the worktree is clean, and the change touches no path that needs a person (hold list in config) and adds no new URL outside docs and tests;
- the last full review verdict recorded by agent-guard is APPROVE, and later commits changed only documentation;
- tests and checks pass in the sandbox, and the real-data checks passed.

A person can approve what the checks held back with `wt merge`. A merge intent is written before the merge so that a crash in between can be proven and recorded afterwards. A bad merge is one `git revert -m 1` away. In PR mode nothing is merged automatically. A worker also does not start while its worktree holds uncommitted settings, hooks, agents or MCP configuration ([launch_guard.py](hooks/lib/launch_guard.py)), because a headless worker would load them.

### Configuration

[config/home.json](config/home.json) holds every default with a note beside each key; `config/local.json` holds the machine's overrides, and invalid values fall back to the default with a warning. [homeconfig.py](config/homeconfig.py) is the only reader. It tracks safety-related values and announces when a local override makes one less strict. Registries in [config/registry](config/registry) list state kinds, events, environment variables and rule vocabularies, so hooks and conventions share one definition. Headless sessions load only committed settings (`--setting-sources user,project`, `--strict-mcp-config`; see [headless_claude.py](hooks/lib/headless_claude.py)).

## Trust boundaries

| Actor or file | What it can do | What stops it doing more |
|---|---|---|
| Agent (any role) | Call its tools | Permission deny list and sandbox in [settings.json](settings.json); role scope in [plan_guard](hooks/guards/plan_guard.py) and [write_scope](hooks/guards/write_scope.py); after-the-fact comparison in [agent-guard](hooks/guards/agent_guard.py) |
| Agent and `.hook-only/` | Read hook state | Writes are denied by permissions and the sandbox; state is written through [statefile.py](hooks/lib/statefile.py), a convention checked by [conformance.py](hooks/tools/conformance.py); a hook-read-only part is hidden from agents entirely |
| Worker and the plan | Read and edit its worktree copy | The approved plan, the verification spec and the review records live in the main checkout or hook state, where the worker cannot write |
| Gate commands | Run tests and checks | A bubblewrap sandbox with no network; no usable sandbox means no run ([qg_common.py](hooks/lib/qg_common.py)) |
| Hooks themselves | Run outside the agent's sandbox, for example to merge | They decide only from recorded facts and git, never from an agent's text; guards fail closed ([hookio.py](hooks/lib/hookio.py)) |
| Network | Reach allowed domains | The sandbox allow list in settings; a per-command domain request is hard-denied by the auto-mode rule in settings |
| Headless worker | Load settings and hooks | Only user and project sources, no local settings, no MCP servers from files; no start while such files are uncommitted ([launch_guard.py](hooks/lib/launch_guard.py)) |
| Local overrides | Change any config value | Safety-related loosening is announced, not refused: the local file belongs to the person running the machine |

## Limitations

- Hooks bind only what Claude Code exposes as events and what a hook can read. The model-facing text parts of the design remain advisory, which is why anything that must hold is made a hook.
- Linux or WSL2 with bubblewrap, uv and git is required. The cgroup guard needs a systemd user session and cgroup v2, and otherwise reports that it is off.
- Mutation testing is textual, applies to changed lines that tests execute, and cannot judge a survivor by itself; a reviewer does.
- Python and Go get every gate out of the box. TypeScript gets the size checks; its coverage and mutation gates need the repository's own commands.
- Real-data verification exists only when the planning session wrote a spec for the topic.
- The code reviewer is blind to the plan but is resumed between rounds, so it remembers its own earlier findings; fully independent rounds need [blind-review](skills/blind-review/SKILL.md).
- Refusal loops are bounded: after the configured number of refusals or blocks the decision goes to a person rather than retrying forever or passing silently.
- Local mode merges without a person reading the diff, on the strength of the recorded checks; a repository that wants a person in the loop uses PR mode or adds paths to the hold list.
- The public version contains no tests.

## Extending

- Conventions for hooks, state files, events, reports, settings and markdown: [hooks/RULES.md](hooks/RULES.md).
- A new hook, state kind or event starts from the generator [new-artifact.py](hooks/tools/new-artifact.py); a new registration goes into [hook_entries.py](hooks/lib/hook_entries.py) and `settings.json`, and [hook-entries.py](hooks/tools/hook-entries.py) checks that the two agree.
- Static conformance of the conventions is checked by [conformance.py](hooks/tools/conformance.py) and path references by [config-inventory.py](hooks/tools/config-inventory.py).
- A language for the size checks is an entry in [qg_langs.json](hooks/lib/qg_langs.json); its test, coverage and mutation commands are a profile in `config/home.json` (`toolchains`).
