# Claude Code Development Framework

This tree contains the Claude Code home runtime and its development tools. When installed, its files live under the home root, and paths in the documentation and configuration are relative to that root. Public releases use this same installed-home tree and omit the configured verification-only and private-data paths. The LangGraph driver runs planned topic flows in dedicated Git worktrees; hooks provide event handling, policy guards, state recording, and the `wt` command bridge. Conversation skills help a person and Claude plan and work directly.

[Traditional Chinese](README.zh-TW.md)

## Quick start

After [installation](#installation), open Claude Code in the main checkout. Use `/repo-plan` and save the agreed plan in `plans/topics/<topic>.md`. Include a line such as `Branch: fix/api/<topic>`. Launch the topic in the same session:

```text
wt launch <topic>
```

A `fix/` branch selects minor-fix and a `feature/` branch selects feature-flow. The driver creates the branch and worktree. Use `wt status`, `wt resume <topic>`, and `wt stop <topic>` to manage the run. `wt queue <topic>` queues topics in local mode; `wt queue` shows the queue and starts eligible runs. A held local merge can be approved with `wt merge <topic>`.

## What runs where

- **Conversation skills** support interactive planning and direct development.
- **LangGraph flows** own the topic lifecycle and role sequence. The minor-fix flow and the feature-flow blueprint run QA, development, review, and configured gates with bounded repair and decision paths.
- **Hooks** enforce event-level guards, record state and reports, and bridge typed `wt` commands to the driver. They do not orchestrate the topic flow.
- **Gates** run checks such as static analysis, coverage, mutation, and security checks under their configured process and sandbox limits.

Local mode may merge after the driver's recorded checks and merge conditions pass. PR mode leaves integration to the person.

See [ARCHITECTURE.md](ARCHITECTURE.md) for components, state, and trust boundaries, and [hooks/RULES.md](hooks/RULES.md) for active hook contracts.

## Requirements

- Linux or WSL2 with kernel support for Landlock ABI 3 or later and user namespaces
- For the built-in role adapter and interactive commands, install [Claude Code](https://docs.claude.com/en/docs/claude-code) and sign in. The installer can complete without it. To target another CLI, implement its argument and response handling in a dedicated adapter. See [Driver and role nodes](ARCHITECTURE.md#driver-and-role-nodes).
- Python 3, [uv](https://docs.astral.sh/uv/), Git, and a Rust toolchain with Cargo
- bubblewrap (`bwrap`) for sandboxed quality gates
- Optional: systemd user session with cgroup v2 for gate resource limits; Go toolchain for Go repositories and automatic installation of Go-based scanners

## Installation

1. Back up your existing `~/.claude`, then clone this repository as `~/.claude`.
2. Run `bash ~/.claude/install.sh` to activate the root ignore file and check prerequisites. The default command reports missing items. A new clone needs locally built binaries.
3. Review `~/.claude/settings.json` for machine-specific sandbox paths, allowed network domains, model, and permission mode.
4. Put machine-specific overrides in `~/.claude/config/local.json` and personal instructions in `~/.claude/rules/`. The local configuration (not included in the public version) is ignored by Git.
5. With network access, run `bash ~/.claude/install.sh --install`. It uses Python’s venv and pip to download wheels for offline sessions, fills the uv cache, fetches locked Cargo dependencies and builds missing Rust tools. It installs missing Gitleaks and OSV-Scanner executables using Go, Semgrep Community Edition and GuardDog using uv, and cargo-audit using Cargo. Existing executables and custom scanner locations stay under your control. The installer never runs sudo.
6. Follow any remaining prerequisite instructions. After a source update, rebuild the local binaries with `python3 ~/.claude/hooks/tools/build-gates.py`.
7. Check the installation and configuration:

   ```bash
   bash ~/.claude/install.sh
   python3 ~/.claude/config/homeconfig.py check
   ```

## Configuration

- `config/home.json` contains runtime defaults; `config/local.json` (not included in the public version) contains machine-local overrides.
- `config/registry/` defines registered state kinds, events, environment variables, and rule vocabularies.
- A repository may provide its own quality-gate commands and project settings under its `.claude/` directory. Those are read in the context of that repository.

Read an effective home setting with `python3 ~/.claude/config/homeconfig.py get <section> <key>`.

## Troubleshooting

| Symptom | Check |
|---|---|
| `wt` command is not handled | Confirm hook registration in `settings.json`; inspect the driver's status for a run-specific error. |
| A gate cannot start | Check that `bwrap` is installed and that the configured gate toolchain is available. |
| A role cannot reach a domain | Review the repository sandbox's allowed network domains. |
| A role cannot find a tool | Configure the tool path in `config/local.json` (not included in the public version) under the relevant toolchain setting. |
