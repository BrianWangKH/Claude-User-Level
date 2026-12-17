---
name: finish-worktree
description: Review a merged feature's cost and friction with the user, then remove its worktree (the local branch is kept). Main checkout only.
when_to_use: After the user says a feature's PR has been merged.
argument-hint: "<topic>"
disable-model-invocation: true
---

The LangGraph driver owns planned topic runs and records their cost and status. This skill handles the remaining human review of cost and friction, then asks the finish-worktree hook to verify and remove the merged worktree. Do not use the retired automatic finish or merge scripts.

## 1. Harvest cost and friction (before anything is removed)

Record the plan and cost information before step 2 removes the worktree and its local files.

1. Read `../worktrees/<topic>/plans/<topic>.md` with the Read tool (Bash can't see `plans/`): the plan's class and the `## Cost` and `## Friction` sections. Also Read `plans/friction.md` in the main checkout if it exists.
2. Record the cost history in one command:
   ```bash
   python3 ~/.claude/scripts/cost-history.py import ../worktrees/<topic> <date> <topic> <branch> <class>
   ```
   It imports subagent rounds from the hooks' records. Driver run-cost records are owned by the driver and are not imported by this command. Only rows the hooks can't know need an `add` each (Bash can't read `plans/`, so you pass the values you read): the `orchestrator` rows of `## Cost`, and for an interactive session, a `branch` row with the actual minutes and `est: none`:
   ```bash
   python3 ~/.claude/scripts/cost-history.py add <date> <topic> <branch> <class> <agent> <round> "" "" <estMin> <actMin> <estUsd> <actUsd> "<note>"
   ```
   Put the gap reasons from `## Cost` into the summary below, not the history.
3. `python3 ~/.claude/scripts/cost-history.py rows ../worktrees/<topic>` lists the subagent rounds for the summary.
4. Summarise for the user, in the user's preferred language: total cost, where it ran over or under its estimate and why, and each friction item.
5. For each friction item, propose a destination and discuss it with the user: project config (project `CLAUDE.md`, project skills), user config (`~/.claude`: global `CLAUDE.md`, agents, skills, hooks, settings), TODO, or nothing. Change nothing until the user agrees. Point out items that will clearly keep recurring. You never write `~/.claude`: a user-config item becomes a change the person makes in their own `~/.claude` source (playbook route `home-config`).
6. Remove the handled items from `plans/friction.md`.

If the user wants to skip this, say once that the worktree's records will be lost, then continue. Step 2 is never skipped: it takes no discussion.

## 2. Remove the worktree

The finish-worktree hook runs the check and removal through the driver's finish logic (`driver/finish_worktree_node.py`). It checks the merge against the recorded target, fetches origin in origin flow mode, removes the worktree, and records the finish. Run exactly this command, with nothing added:

```bash
bash ~/.claude/skills/finish-worktree/finish-worktree.sh <topic>
```

The hook replaces the call with its result, `finish-worktree hook ran this command outside the sandbox with --remove (exit N); this is its result: ...`. Do not run the command again.

- Exit 0 (`OK` or `REMOVED: worktree ...` in the result): report it, including the batch-delete command the result prints for merged branches; the user runs that whenever convenient. The branch is kept: deleting it writes `.git/config`, which a running sandboxed command can lock.
- Exit 1 (`FAIL`: not merged yet, uncommitted work, a clean rule that could not run…): report the reason to the user and stop. Never delete anything yourself.
- Exit 3 (a failed fetch of origin, or a helper that could not run) or a result without the `finish-worktree hook` text: report it and stop.

Never pass `--remove` yourself.
