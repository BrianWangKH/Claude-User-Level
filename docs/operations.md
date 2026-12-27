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
| `wt resume empty-response retry` | At a stop caused by a gate error: run the stopped gates again on the files as they are now. |
| `wt resume empty-response repair qa <note>` | At a stop caused by a gate error: QA repairs the tests with the stop's reason and your note, then the gates run again. |
| `wt resume empty-response repair dev <note>` | The same for the developer and the implementation. A hot fix has one worker: use `repair worker <note>`. |
| `wt merge empty-response` | Approve a held local merge after checking the proposed change. |
| `wt env approve empty-response -- <reason>` | Approve the environment tests a stop lists. Each must fail on the base and pass on the change. The same command approves a listed removal of such a test, which needs no run. |
| `wt env approve empty-response green-green 1,3 -- <reason>` | The same, but the cases with these numbers must pass on both sides. Without numbers: all of them. |
| `wt env test empty-response` | Run the approved environment tests for the HEAD the stop names. Read [what that opens](security.md#the-sandbox-of-the-environment-tests) first. |
| `wt queue empty-response` | Queue a local topic. |
| `wt queue` | Show the queue and start eligible topics. Use status for observation alone. |

`wt status` lists the answers a stop takes and what each does. The note is optional and may take several lines. A stop caused by a gate error refuses any other answer and keeps waiting. Status also lists what a skipped scanner or linter did not check.

A run that stops for [environment tests](quality.md#tests-that-need-an-environment) shows its commands in the status and in the pane. At a stop that asks for an approval, any words given to `wt resume` go to the role that wrote the tests; no words approve anything. `wt env test` refuses a worktree with changes and a HEAD other than the one shown. `wt stop` ends a test run. A run that was stopped, timed out or found no environment records nothing: the topic waits as before, and the status gives the reason of the last attempt. Tasks of an Epic cannot use these commands. Run such a task as a topic of its own.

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

## After a source update

Rebuild the gate binaries before you release or apply a new version, in the checkout you apply from:

```bash
python3 src/hooks/tools/build-gates.py
```

In an installed home the command is `python3 ~/.claude/hooks/tools/build-gates.py`. The `coverage-gate` binary starts every sandboxed Python gate command, so a missing or older one makes those commands refuse to run. They report the reason; they never run without the sandbox.

Finish active runs first (see below).

## What Go builds cost

Each role and gate command builds into a private Go cache and reads your own build cache without writing to it. What you have already built is served from your cache. Anything else is built again in each private cache.

Measured once each on one machine with Go 1.27.3, for a module that imports `net/http` and `encoding/json`:

| Cache | Time |
|---|---|
| Nothing cached | 18.1 s |
| Your own warm cache, used directly | 0.5 s |
| Private cache reading your warm cache | 2.1 to 2.8 s |

To avoid the cold case, build and test the project once yourself. Modules must also be in `~/go` beforehand: run `go mod download`.

## When progress stops

1. Read the question or error in status. A decision needs an answer. A failed tool needs diagnosis. A merge hold needs review of the change.
2. Check the target, current revision and pending edits. A pending implementation may be waiting for tests. Preserve it.
3. Resume the existing run after resolving the cause. Starting another controller in that worktree can change the evidence the driver is checking.

Conversation history and graph checkpoints have different lifetimes. A fresh conversation can query the run. An incompatible graph version may refuse a checkpoint. Finish active runs before upgrading and retain their original driver version until they finish.

Local mode can merge when the recorded conditions pass. PR mode leaves publication and integration to the person. Check [merge conditions](../driver/merge_checks.py) when approval and eligibility appear to disagree.
