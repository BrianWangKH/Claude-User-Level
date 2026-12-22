# Review decisions

## Request a revision

A task introduces a writer that emits a new format. The following task upgrades the only reader. Both tasks have passing unit checks against their own fixtures. Between merges the deployed reader rejects new records, and reverting the writer leaves those records in storage. Require proof that the existing reader can consume the output before enabling the writer.

## Accept a different implementation

The plan requires two clients to show the same run status after a worktree disappears. It identifies an existing status reader, defines the observable result and covers both clients. A reviewer would prefer a new service. Without a caller or consistency requirement that the existing reader cannot satisfy, that preference gives no reason to delay the task.

## Raise a decision through QUESTIONS

The request requires historical reports but gives no authority to retain raw conversations. A plan proposes keeping every prompt indefinitely. Identify which requested metric needs that data. If aggregate counters suffice, narrow the plan. If the product truly requires a new retention policy, surface that decision before collection starts.
