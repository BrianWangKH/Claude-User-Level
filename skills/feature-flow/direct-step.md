# Doing an agent's step yourself

Loaded from `agents.md`, "Doing an agent's step yourself" (`cat ~/.claude/skills/feature-flow/direct-step.md`), before you do any finding of a review round yourself.

Only two steps may be done without the agent: revising the test plan after a spec-reviewer round, and fixing doc-only findings after a code-reviewer round. Tests and implementation never: agent-guard keeps those roles apart. Do it yourself only when both hold; otherwise dispatch:

1. **Every finding is local:** wording, or adding or adjusting cases under an existing rule. No new rule, no changed decision, no new external fact.
2. **Cost:** `direct ≤ 0.5 × dispatch`, both in USD:
   - `direct = edits × r × (C × read + 3000 × write)` at your own model's prices (`home.json` (`prices`); a headless orchestrator writes the 1-hour cache): `edits` = separate places to change; `r` = requests per edit (1 when the file's text is already in your context, else 2); `C` = your current context size; each request carries about 3k of new input and output.
   - `dispatch` = your corrected estimate for that agent's round (Dispatching an agent, step 2).
   - Half, because your context stays for the rest of the run: every token you add is paid again on each later request. Late in a run `C` is large, so the formula favours dispatching.

Before editing, add an `orchestrator` row to `## Cost` with `direct <n> vs dispatch <m>` in the gap reason; fill the actual minutes after. The review that follows (spec-reviewer re-review, next code-reviewer round) still runs.
