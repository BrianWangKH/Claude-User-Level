# Claude Code Dev Flow

A `~/.claude` configuration that turns Claude Code into a small, test-first development team.

Left to itself, a coding agent can skip tests, grade its own work and drift from the plan. This configuration splits the job into planning (with you) and building (a background worker with specialist subagents), and enforces the rules with hooks instead of prompts, so an agent cannot talk its way past them.

[Traditional Chinese](README.zh-TW.md)

## Quick start

After [installing](#installation), in your own terminal and outside any git repository:

```bash
bash ~/.claude/templates/new-repo.sh my-app --lang python
```

Then open Claude Code in `my-app-Workforest/my-app/` and:

1. Type `/repo-plan` and talk through your first task until the plan is settled.
2. Type `wt queue <topic>` to start building it.
3. Watch with `wt status`. When every check passes, the work is merged into your local `main`.

## Features

- **You plan, a worker builds.** The plan is agreed in a normal session; a background worker builds it in its own git worktree, so your checkout stays untouched.
- **Tests come first.** A test planner, spec reviewer, QA, developer and a code reviewer who never sees the plan each do one job.
- **Rules are enforced, not requested.** Hooks block out-of-role edits, check function size, complexity, coverage and mutation results, and stop runs that overspend.
- **Checked on real data.** A finished branch can be verified by scripted checks and an independent verifier agent before it merges.
- **Hands-off merging.** In local mode, finished work is merged and cleaned up for you; queued work starts in turn.
- **A worker pane.** A side panel shows each worker's progress and spend, with launch, resume and stop buttons.

## Requirements

- Linux or WSL2
- [Claude Code](https://docs.claude.com/en/docs/claude-code), logged in, with auto permission mode, the sandbox and plugin directories (the bundled `settings.json` uses all three)
- Python 3 and [uv](https://docs.astral.sh/uv/)
- git
- bubblewrap (`bwrap`), which runs the quality gates without network access
- Optional: a systemd user session with cgroup v2 (resource limits for gates) and a Go toolchain (for Go repositories)

## Installation

1. Back up your existing `~/.claude`, then clone this repository as `~/.claude`.
2. Open `~/.claude/settings.json` and adjust what is specific to your machine: the sandbox paths (`/mnt` and `/run/WSL` exist only on WSL2, `/run/user/<uid>` needs your user id), the allowed network domains, `model` and `permissions.defaultMode`.
3. Put your own values in `~/.claude/config/local.json` and your personal rules, such as reply language, in a file under `~/.claude/rules/`. Both stay out of git.
4. Check the result:

   ```bash
   python3 ~/.claude/config/homeconfig.py check
   ```

## Usage

Type these in a Claude Code prompt. `/repo-plan` starts a conversation; the `wt` commands are answered by a hook and cost no model turn.

| You type | What happens |
|---|---|
| `/repo-plan` | You and Claude settle a plan; Claude opens a worktree for it |
| `wt queue <topic>` | The worker starts, or waits its turn if others are running |
| `wt status` | Shows what each run is doing |
| `wt resume <topic>` | Continues a worker that stopped to ask you something |
| `wt merge <topic>` | Approves a merge the checks held back |

Also available: `wt launch`, `wt stop`, `wt wrapup`, `wt reconcile`, and `/finish-worktree` and `/pr-conflict` for PR mode. The worker pane plugin adds `wt pane` (open the panel), `wt auto` (start workers automatically after planning) and `wt local` (switch mode).

**Local mode and PR mode.** In local mode the finished branch is merged into your local `main` when all checks pass. In PR mode you push and open a pull request yourself. Repositories made by `new-repo.sh` start in local mode; any other checkout starts in PR mode until you run `wt local on`.

## How it works

```
/repo-plan  ->  worker in its own worktree  ->  checks  ->  merge
 (you)          qa-planner, spec-reviewer,      gates,      (local main)
                qa, developer, code-reviewer    verifier
```

The planning session writes the plan, the estimate and any real-data checks. The worker follows the plan step by step; hooks run quality gates at each hand-back and commit, and budgets stop a run that overspends. When a decision needs a person, the worker stops and notifies you. The merge conditions are listed in `hooks/worker/auto-merge.py`.

Quality gates cover function size, complexity against coverage, and mutation results. Python and Go work out of the box. TypeScript files get the size checks automatically; its coverage and mutation gates need the repository to list `typescript` in `.claude/quality-gates.json` with its own commands. When the machine supports it, gate commands also run under CPU and memory limits (`cgroup_guard`).

The role of every skill and agent is described in its own file under `skills/` and `agents/`; the design of the whole system is in [ARCHITECTURE.md](ARCHITECTURE.md); the conventions for changing hooks are in [hooks/RULES.md](hooks/RULES.md).

## Configuration

- `config/home.json` holds every default, with a note beside each key explaining it.
- `config/local.json` holds your overrides; invalid values fall back to the default with a warning.
- A repository can set `.claude/quality-gates.json` (test, coverage and lint commands), `.claude/flow.json` (queue limits) and `.claude/guard-paths.json` (which paths are tests).

For example, to give budgets more headroom:

```json
{ "budget": { "budget_headroom_factor": 1.5 } }
```

Read one effective value with `python3 ~/.claude/config/homeconfig.py get <section> <key>`.

The public version holds no tests and no public-check or rehearsal tooling: `hooks/tests/`, the mod tests, `hooks/tools/public-check.py` and `hooks/tools/rehearse.py` are not included in the public version (`public_check_verification_only` in `config/home.json`).

## Troubleshooting

| Symptom | Fix |
|---|---|
| `wt ...` does nothing | The hook is not registered; check `UserPromptSubmit` in `settings.json`. For `wt pane`, `wt auto` and `wt local`, check `CLAUDE_CODE_PLUGIN_DIRS` instead |
| A gate says `bwrap unavailable` | Run `bwrap --ro-bind / / --unshare-net true` to see why |
| A worker cannot reach a domain | Add it to the repository's `.claude/settings.json` sandbox allow list, then `wt resume` |
| A worker cannot find a tool | Set its path in `config/local.json` under `toolchains.tools` |
| A change to `quality-gates.json` has no effect | Gates read it from the integration branch; merge it first |
