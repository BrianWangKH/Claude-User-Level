# How Claude-User-Level is validated

The test suite exercises the harness itself. The quality gates you run in a project evaluate that project's changes. They answer different questions. The harness test suite runs before publication and is not included in the public distribution.

## Scenarios we check

| Scenario | Expected evidence |
|---|---|
| QA adds coverage during a repair | The pending implementation survives the round. |
| A new test exposes a defect | The developer receives the repair without another unnecessary QA pass. |
| CRAP blocks a feature | Coverage repair occurs before mutation and review. |
| A hot fix worker changes protected settings | The change cannot proceed to a normal commit. |
| A reviewer infers behavior that disagrees with the plan | The feature returns for a decision or repair and repeats acceptance checks. |
| An interrupted run resumes | Previously completed work is preserved and the pending decision is consumed once. |
| A revision changes after review | Stale evidence cannot authorize local integration. |

## Read the evidence by layer

**Graph rehearsals** use controlled role responses and gate outcomes to exercise routing, failure and recovery paths. Deterministic inputs make it possible to reproduce rare branches. They cannot predict how a model will reason about your code.

**Integration checks** use real Git repositories, worktrees, persisted graph state and subprocesses where the behavior depends on them. Sandbox checks need a host that can exercise the relevant kernel features. An environment skip leaves that case unverified on that host.

**Role rehearsals** separate two questions. A live call for each selected role checks that the model receives its inputs and returns a report the role parser accepts. This uses model quota. A separate scripted check drives the real Claude Code executable with predetermined tool requests. It checks that a role can use its own scratch space while attempts to cross protected boundaries are denied. The scripted portion does not require paid inference. Neither result predicts the quality of a future implementation.

**Installation checks** exercise the candidate home layout with machine-local settings kept separate. A source checkout can contain files unavailable after installation. This is why the installed layout deserves its own checks.

## Verify your own setup

Run the [installation checks](../README.md#installation), then use a [disposable first topic](getting-started.md). Inspect the selected graph, changes, gate outcomes and final revision. Record skipped checks alongside passes. This description covers the methods used during development and does not certify an individual release or host.
