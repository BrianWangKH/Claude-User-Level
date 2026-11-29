---
name: new-worktree
description: Create the feature branch and its git worktree for a planned topic from the integration branch (a fresh fetch of origin, or the local main in local mode), then write the plan into it. Main checkout only.
when_to_use: From skill repo-plan, once scope and decisions are settled with the user.
argument-hint: "<type>/<scope>/<topic>"
---

A hook fetches origin when this skill is invoked; the script refuses if that fetch failed or is stale. In local mode (`bash ~/.claude/scripts/flow-mode.sh` prints `local`) there is no fetch: the branch starts from the local main.

1. Run, with the branch from the arguments, exactly this command and nothing else in the same call:
   ```bash
   bash ~/.claude/skills/new-worktree/new-worktree.sh <type>/<scope>/<topic>
   ```
   The sandbox can't write `.git/worktrees`, so the new-worktree hook runs this command for you outside the sandbox (every check, then the branch and worktree) and then denies the Bash call so it never runs in the sandbox. The result comes back as that denial: `new-worktree hook ran this command outside the sandbox (exit N); this is its result: ...`. With exit 0 that denial is the success; don't run the command again. On a non-zero exit, `FAIL`, a hook error, or a result without that `new-worktree hook` text, report it to the user and stop. Don't work around it.
2. Write the plan with the Write tool to the `plan:` path in the hook's result (format: `~/.claude/skills/repo-plan/handoff.md`, "Hand off", for the topic's class).
3. Continue with `handoff.md`, "Hand off" step 3 onward. The default there is to start the headless worker ("Worker"); don't tell the user to open a desktop session unless they asked for that.

Never start development in the main checkout.
