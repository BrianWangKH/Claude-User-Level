# Working with agents

Loaded together with the class steps (feature-flow SKILL.md, Mode) for every class that dispatches subagents.

## Fresh agent or resume

A subagent's prompt cache lives 5 minutes (subagents get the 5-minute TTL even on a subscription: https://code.claude.com/docs/en/prompt-caching.md), so a resume after a pause re-writes the agent's whole context at the cache-write rate on its first request. For a fix round (review findings, a wrong test, a failing case) spawn a new agent and give it the findings verbatim with files and lines. Resume with SendMessage (by agent id, from the background agent's completion notification) only when the remaining work is larger than the agent's context and needs what it learned, or when a reviewer re-checks its own findings (spec-reviewer, code-reviewer).

## Dispatching an agent

Every first message to an agent, and every resume that starts new work, contains:

1. **Requirement, goal, scope, done condition:** where the plan's `## Requirement` is; the agent reads it first, every round, before any finding.
2. **Size and constraints:** give the agent the concrete owned files, acceptance criteria, focused checks, and any user-set time or scope limit. Do not add retired `Estimate:` / `Budget:` prompt fields; the old budget and dispatch hooks no longer process them.
3. **Test scope:** narrowest runs while iterating, the full suite only to confirm.
4. **No git writes:** "Don't commit, stash or switch branches; I commit." Fix rounds too.

Quality gates still run at their registered workflow steps. If a gate blocks a hand-back or commit, preserve its result, report the finding, and route the fix to the appropriate role; do not infer an automatic dispatch or resume from a gate message.

Then tell the user, in the user's preferred language, in one line: which agent, what it owns, and what result it will deliver.

While an agent works, you can keep discussing with the user, read files and edit `plans/` freely. Don't change files that git tracks or reports as untracked; if such a change can't wait, make it and tell the agent what changed in your next message to it. Never do so while a reviewer runs.

## Doing an agent's step yourself

Before you do any finding of a spec-reviewer or code-reviewer round yourself instead of dispatching: `cat ~/.claude/skills/feature-flow/direct-step.md` and follow it.

## When an agent returns

- Record actual work and any gap reason in `## Cost` / `## Friction` at wrap-up when the plan uses those sections.
- `BLOCKED`: decide must-fix / TODO / ask the user (below), and tell the user why.
- Tell the user actual vs estimate, and the reason when it ran over.
- Before routing a problem an agent reports to another agent (a test or doc it calls outdated or wrong), verify it yourself: Grep and quote the line.
- Agent reports are in English. Summarise them for the user in the user's preferred language, with pass/fail counts, actual vs estimated cost, and anything the user must decide or tune by hand.
