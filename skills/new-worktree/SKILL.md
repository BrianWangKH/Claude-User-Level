---
name: new-worktree
description: Create an interactive topic worktree for a settled plan. Main checkout only.
when_to_use: From skill repo-plan when the user wants interactive development instead of a LangGraph run.
argument-hint: "<type>/<scope>/<topic> [target]"
---

This skill creates a worktree for interactive development. A LangGraph run has a separate entry point: save the plan at `plans/topics/<topic>.md`, then tell the user to run `wt launch <topic>` from the main checkout. Never create a branch or worktree first for that flow; the driver owns both.

1. For this interactive flow, run exactly the command below with the branch from the arguments and nothing else in the same call:
   ```bash
   bash ~/.claude/skills/new-worktree/new-worktree.sh <type>/<scope>/<topic> [<target>]
   ```
   The new-worktree hook runs it outside the sandbox, checks its result, and denies the Bash call so it never runs in the sandbox. The result comes back as `new-worktree hook ran this command outside the sandbox (exit N); this is its result: ...`. Exit 0 is success; do not run it again. On non-zero exit, `FAIL`, a hook error, or missing hook result text, report the result and stop. Do not work around it.
2. Write the plan with the Write tool to the `plan:` path in the hook result (format: `~/.claude/skills/repo-plan/handoff.md`), following `handoff.md`, "Hand off" for the topic's class.
3. Continue interactive development in the created worktree using `/feature-flow <topic>`. Do not start a headless worker or start development in the main checkout.
