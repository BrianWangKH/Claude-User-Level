---
name: pr-conflict
description: Check a topic's open PR for conflicts with its recorded target branch after a fresh fetch, then continue the topic through the LangGraph driver. Main checkout only.
when_to_use: When the user says a topic's PR shows conflicts, or asks whether it still merges cleanly.
argument-hint: "<topic>"
disable-model-invocation: true
---

Run exactly this command, with nothing added. The pr-conflict hook runs it outside the sandbox (it fetches origin there) and denies the call; the output comes back as the deny reason, and its first word is the result:

```bash
bash ~/.claude/scripts/pr-conflict.sh <topic>
```

- `FAIL`: report the reason to the user and stop.
- `MERGED` / `OK`: tell the user there is nothing to resolve. No merge commit is made just because the target branch moved.
- `CONFLICT:`: list the files for the user, then continue the topic's LangGraph run through the driver's merge flow. Read the topic plan and feature-flow `merge.md` in its worktree before resolving:
  - **Continue** with `wt resume <topic>` so the LangGraph driver resumes the existing run. If there is no run, direct the user to open the topic's worktree and use `/feature-flow <topic> merge`.

  The worktree's `plans/<topic>.md` remains the source for decisions and scope; add merge findings there if the plan requires it.
- When the run ends or stops, read its state with `python3 ~/.claude/driver/minor_fix_run.py status --topic <topic>` and act on it. `waiting`: bring the decision to the user, record it in the worktree plan, then use `wt resume <topic> <decision>` (a stop caused by a gate error takes only the answers its status lists). `stopped`: resume only after its recorded blocker is resolved. `done` → the push command; the PR updates itself.

The worktree session never fetches; the merge uses the `origin/<default>` this fetch brought in (worktrees share the repo's refs).
