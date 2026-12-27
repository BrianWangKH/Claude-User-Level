# Your first topic

There are two directories to keep straight. The harness lives in your Claude Code home. The work happens in the Git project you open in Claude Code. Run the [installation checks](../README.md#installation) in a terminal, then open a disposable copy of a project with a working test command.

## 1. Establish the project baseline

From the project's main checkout, run this in a terminal.

```bash
python3 ~/.claude/scripts/repo-check.py
```

Read the final state and any missing items. In the Claude Code conversation, invoke `/repo-plan`.

| State | Next step |
|---|---|
| new | Follow kickoff. Agree on the project scope names, setup, test commands, target branch and integration policy. |
| incomplete | Review the missing items with the planner and complete setup before feature work. |
| ready | Confirm that the project's own tests run and that the intended branch is checked out. |

Check the [driver language](customization.md#check-the-driver-language) before launch. It defaults to Python even when the project contains other languages.

A repository layout check cannot tell whether your tests exercise the right behavior. Run the project's normal test command on the baseline. For your first run, choose PR mode if you want to inspect the result before integration. [Configure project conventions](customization.md).

### Check where the change can land

Run these read-only commands in a terminal from the project’s main checkout.

```bash
git status --short --branch
python3 ~/.claude/config/homeconfig.py flow-mode
python3 ~/.claude/config/homeconfig.py integration-branch
```

The last command describes this checkout. Check the intended topic target separately if the project overrides it. A freshly initialized repository needs its first commit before it has a usable branch tip. Resolve a detached HEAD or missing base before launch.

| Mode reported | What you need | Who integrates |
|---|---|---|
| `origin` (default) | A reachable origin and the target branch there | You handle the PR and final integration. |
| `local` | The local target branch, checked out in the main checkout for merge | The driver can merge once its conditions pass. |

A local-only practice repository has no remote for the default mode. With the wt pane loaded, type `wt local` yourself at the Claude Code prompt to inspect the mode. Use `wt local on` to select local integration for **future topics** in that checkout, or `wt local off` for PR mode. Make this choice before launch. Each topic keeps its recorded mode and target.

For a new project with no scope table yet, the kickoff topic is `feature/docs/repo-init`. Complete project setup before trying the example below.

## 2. Agree on the smallest useful change

Imagine a client that parses every successful response as JSON. The following fictional plan excerpt shows the boundary between an acceptable empty response and a malformed one. Use a scope defined in your project's scope table.

```markdown
# Empty response
Branch: fix/api/empty-response

## Goal
Return the client's existing empty result for HTTP 204.

## Acceptance
- 204 with no body returns the empty result.
- 200 with valid JSON still returns the decoded value.
- 200 with malformed JSON still raises the existing parse error.

## Out of scope
Do not change retry policy, error types or other status codes.
```

Have the planner record the agreed plan in `plans/topics/empty-response.md`. The driver expects exactly one Branch line. Its last component must match the file stem. Include essential inputs in the plan. Adjacent scratch files do not automatically follow it into the worktree.

## 3. Start and observe

This example launches one fix. For a multi-task request, use the [local Epic command](../ARCHITECTURE.md#run-a-local-epic) instead of the conversation commands below.

Type each command in the Claude Code conversation in the main checkout.

```text
wt launch empty-response
wt status empty-response
```

Let launch create the branch and worktree. The copied plan in the worktree is under `plans/empty-response.md`. A successful launch means the run started. Check its node, outcome and pending question before taking any action.

To develop the topic in conversation instead of a driver run, type `/new-worktree` with the plan's branch in the main checkout, then `/feature-flow empty-response` in the new worktree. In PR mode, `/pr-conflict empty-response` checks the open PR for conflicts with its target branch after a fresh fetch. After a merge, `/finish-worktree empty-response` reviews the topic's cost and removes its worktree.

## 4. Inspect the result

Look for the regression case and the implementation change. Check what happened on the original code, which gates ran or skipped, and whether review covered the final revision. In PR mode, inspect and integrate the branch yourself. In local mode check whether the driver merged or requested approval.

[Operate a run](operations.md) · [Understand a repair loop](workflows.md)
