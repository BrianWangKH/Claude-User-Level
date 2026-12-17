---
name: feature-flow
description: Develop a planned topic in its git worktree (never in the main checkout) - run the test-first agents (qa-planner, spec-reviewer, qa, developer, code-reviewer) from the plan to the PR description, or carry out a small fix, presentation, docs or investigation branch. Planning happens in the main checkout with skill repo-plan.
when_to_use: In a worktree with its topic to develop it; whenever unsure which agent or reviewer runs next.
argument-hint: "<topic> [merge]"
disable-model-invocation: true
---

# Feature flow

You are the **interactive development session** coordinating work in one topic worktree; the dispatched agents perform their assigned steps. This skill guides conversation-based development. Planned LangGraph runs are advanced by the driver. If the project has a `project-flow` skill, load it now: it holds the project's test command, protected test paths and other project-only steps. Load skills `principles`, `principles-manager` and `principles-builder` too (Skill tool): run `decide` before each dispatch decision and verdict, `fix` on any failure, `claim` before any report or STATUS line.

## Mode

Checkout (checked when this skill loaded): !`bash ~/.claude/scripts/where.sh`

If no result appears above, run `bash ~/.claude/scripts/where.sh` yourself.

Check `plans/<topic>.md` with the Read tool: Bash runs in the sandbox, which hides `plans/` (an `ls plans/` shows it empty although the plan is there).

| Where | Plan | Do |
|---|---|---|
| main checkout | — | Stop: planning is `/repo-plan`. Never develop here unless the user explicitly asks for it. |
| worktree | `plans/<topic>.md` missing or lacks scope / rules / decisions | Stop and tell the user to plan it from the main checkout. Don't guess. |
| worktree | plan ready, argument `merge`, or a LangGraph driver's merge prompt (`Merge mode:`) | Load `agents.md` and `merge.md` (resolve conflicts with the recorded target branch) instead of the class steps; after a compaction or a resume, load those two again, not the class steps. |
| worktree | plan ready | Load the steps for its class, then follow them together with the rules below. |

The step files sit next to this file, outside the working directory, where the Read tool can't reach. Load the class's files with one Bash call: `cat ~/.claude/skills/feature-flow/<file> ~/.claude/skills/feature-flow/<file>`. After a compaction they are gone from your context (only this file is re-attached): load them again the same way before the next step.

| Class (in the plan) | Steps |
|---|---|
| logic, wiring (test-first) | `agents.md` `test-first.md` |
| small fix | `agents.md` `small-fix.md` |
| presentation | `presentation.md` |
| docs, investigation | `docs-investigation.md` |

## Rules that come first

- **Round cap** (principles-manager D14): the review loops counted are spec-reviewer ↔ qa-planner and code-reviewer ↔ qa/developer, each up to `home.json` budget `flow_review_rounds_max` rounds without APPROVE. Rounds caused by a rule the user changed mid-way count from that change.
- **Never guess open questions:** spec conflicts and `to be discussed` items go to the user. `to be discussed` parts are never implemented or tested.
- **Models** are fixed in each agent's frontmatter. The only override: if `developer` is stuck on the same tests for 2 rounds, or the change is architectural, spawn a new `developer` with `model: opus` and hand it the previous report. Tell the user when you do.

## Must-fix vs TODO

You decide by the principles and tell the user why:

- **Must fix:** what fails the pass standard (principles-reviewer R6: something got worse, nothing better, or not a step of the design), a rule of the plan broken, a test of this branch failing, or a hole this branch made (R5).
- **TODO:** what this branch didn't cause (a pre-existing problem or hole goes to the plan's known-holes list, D11), out of scope, robustness beyond the plan, nice-to-haves. Attach evidence (symptom, how to reproduce, cost so far); don't send anyone to dig deeper.
- **Ask the user:** when D9 says so (scope or a settled decision changes, the rule is unclear), or fixing it clearly costs more than the remaining budget.

## Records in `plans/<topic>.md`

- **`## Cost`:** record the worktree's LangGraph driver run from its run status and the interactive work you can measure. Keep subagent estimates and actuals in the plan when available; do not rely on the retired worker-budget hooks to create them. `/finish-worktree` imports any rows present in the cost history.
- **`## Friction`:** anything that wasted time or tokens, not only blockers: from agents' `Friction`, from your own work, and whenever the user says "note this" (or the same request in the user's language). Each item: symptom, cost (estimate vs actual), cause, suggested destination (project config / user config / docs / TODO / none). The planning session reads both sections with the user before the worktree is removed.

## Wrap up (every class)

When the class steps reach the wrap-up (and again if a compaction came in between): `cat ~/.claude/skills/feature-flow/wrap-up.md` and follow it.

## Practical notes

- **Your own text:** follow the global `CLAUDE.md` "Output" rules for the person and the current session.
- **Fewer requests:** every request re-reads your whole context. Put independent tool calls in one response (several Bash, Edit or Read calls in one response cost one request; don't chain commands with `&&` or `;`, that gets blocked); Read a file once and don't re-read what is already in your context; don't poll.
- Each round can take 8–35 minutes. Run agents in the background and don't poll.
- Keep branches as small as the user agrees to; cost grows with rounds and with how much each agent reads. Every agent step resends its whole context, even when it is "just running tests".
