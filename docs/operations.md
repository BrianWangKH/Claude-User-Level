# Operate a run

Enter these commands in the main checkout's Claude Code conversation. Replace `empty-response` with the exact topic name.

| Command | Effect |
|---|---|
| `wt status` | Inspect run status across topics. |
| `wt status empty-response` | Read the current node, outcome and any pending decision. |
| `wt launch empty-response` | Create the planned topic and start its graph. |
| `wt stop empty-response` | Request a stop. Check status before touching the worktree. |
| `wt resume empty-response` | Continue a stopped run from its recorded state. |
| `wt resume empty-response <decision>` | Supply the answer requested by a waiting run. Replace the placeholder with the requested decision. |
| `wt merge empty-response` | Approve a held local merge after checking the proposed change. |
| `wt queue empty-response` | Queue a local topic. |
| `wt queue` | Show the queue and start eligible topics. Use status for observation alone. |

To remove an unstarted item from the launch queue, use `wt queue drop empty-response`. To move an already waiting merge ahead of other waiting merges, use `wt queue first empty-response`. The current head keeps its turn.

## Use the pane

With the [wt pane](../mods/wt-pane/) available, select a running graph in the upper tabs. The lower area can include topics that have no running graph. A worktree directory alone does not establish liveness.

Choose the action on the intended topic. For a button that asks for confirmation, press the same action on the same topic again within five seconds by default. If you selected the wrong topic, let the confirmation expire. Look for the resulting state before repeating an action.

## Why a ready topic can still be waiting

There are two queues. The launch queue decides which planned topics can start. The [local merge queue](../driver/merge_queue.py) orders running topics that have reached integration. A topic can be absent from the first and still be waiting in the second.

Suppose two topics start from the same target commit. The first changes the HTTP decoder. The second changes retries around that decoder. Their worktrees keep their edits separate, but the second topic's earlier tests never exercised the new decoder. Once the first topic lands, the second needs to account for the changed target before it can land.

| Observation | What to do |
|---|---|
| A worktree exists but no running tab appears | Check the topic's status. It may be stopped, waiting for input or finished. |
| Another topic is ahead at integration | Let the head of the merge queue finish. Starting another copy of the waiting topic does not advance it. |
| The driver reports a held path or added URL | Inspect the change and destination. Approve only if they belong in this topic. |
| The main checkout is on another branch | Confirm the recorded target and coordinate with the person using the checkout before switching. |
| The checked revision differs from HEAD | Obtain fresh checks for the current commit. A merge approval cannot turn earlier results into evidence for later code. |

## Close the feedback loop

For an interactive worktree, run `/finish-worktree` from the main checkout after merge. Review cost and friction while the topic notes are available. A missed requirement belongs in the work review. An unrelated improvement goes into the backlog. If two workers lost time finding the same test command, put it in the project notes once.

A driver-managed run has its own cleanup and [follow-up step](../driver/todo_node.py). Check status before starting manual cleanup. A second controller could remove files the first still needs.

## When progress stops

1. Read the question or error in status. A decision needs an answer. A failed tool needs diagnosis. A merge hold needs review of the change.
2. Check the target, current revision and pending edits. A pending implementation may be waiting for tests. Preserve it.
3. Resume the existing run after resolving the cause. Starting another controller in that worktree can change the evidence the driver is checking.

Conversation history and graph checkpoints have different lifetimes. A fresh conversation can query the run. An incompatible graph version may refuse a checkpoint. Finish active runs before upgrading and retain their original driver version until they finish.

Local mode can merge when the recorded conditions pass. PR mode leaves publication and integration to the person. Check [merge conditions](../driver/merge_checks.py) when approval and eligibility appear to disagree.
