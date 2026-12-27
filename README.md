# Claude-User-Level

**An engineering harness for autonomous development with verifiable outcomes.**

Created and maintained by [BrianWangKH](https://github.com/BrianWangKH) · [MIT License](LICENSE)

Agree on the outcome, then leave several topics running. When you return, see which decisions need you, whether the regression test caught the original defect and whether the revision about to merge is the one that passed review.

Claude-User-Level runs planned changes in separate Git worktrees. To reserve a limited inference budget for engineering decisions, a LangGraph driver runs checks, records progress, routes repairs and controls integration. Claude Code is the default. You can also assign QA and development to local models through [OpenCode](docs/customization.md#route-qa-and-development-through-opencode-v2).

[Traditional Chinese](README.zh-TW.md) · [First topic](docs/getting-started.md) · [Architecture](ARCHITECTURE.md) · [Design history](docs/evolution.md)

```mermaid
flowchart TD
    Plan["Agreed plan"] --> Topic["Launch a topic in its own worktree"]
    Topic --> Split["Fix or feature · QA and developer"]
    Topic --> Planner["Planned fix · spec planner"] --> Split
    Topic --> Worker["Hot fix · one worker"]
    Split --> Checks["Security · static analysis · suite · CRAP"]
    Worker --> Checks
    Checks --> Review["Mutation and independent review"]
    Review -->|Repair| Repair["Return to the relevant role"]
    Repair --> Checks
    Review -->|Accepted| Finish["Verify and integrate"]
    Finish --> Local["Local merge or hold"]
    Finish --> PR["PR handoff"]
```

The diagram shows the shared stages. [Workflow details](docs/workflows.md) cover test commits, blind review and rechecks when the target moves.

## Choose a task

| What you know | Branch | What happens |
|---|---|---|
| You can describe the defect and the repair | `fix/api/empty-response` | QA writes a regression test. A developer fixes the code. The driver commits tests and implementation separately. |
| The repair is clear but spans several cases | `plannedfix/api/empty-response` | A spec planner maps cases and behavior to preserve. QA and development work separately. Review checks the original request. |
| You can reproduce the symptom but need a diagnosis | `hotfix/api/empty-response` | One Opus worker investigates, tests and repairs in one context. An independent reviewer still checks the result. |
| You want new behavior | `feature/api/empty-response` | A planner and reviewer check the test plan. After implementation, a reviewer infers behavior without the plan. A verifier compares that account with what you approved. |
| One outcome needs several independently reviewable changes | `epic/reports` | [Epic](ARCHITECTURE.md#run-a-local-epic) runs Features in sequence on a local branch. You accept the combined result and control integration into the main branch. |

The diagram covers one topic. Start an Epic from the terminal when you need [one acceptance decision across several topics](docs/workflows.md#when-to-use-an-epic).

Hot fix trades model cost for fewer handoffs. It retains mutation and independent review, but **has no automatic red check**. Ask for evidence that the new test fails on the original code.

## Try it

After [installation](#installation), open Claude Code in the **main checkout of the project you want to change**. Start with a disposable project or branch and check the integration mode. Local mode can merge automatically. PR mode leaves integration to you.

The driver defaults to Python for coverage, mutation and applicable red checks; a repository chooses another language in its quality-gates file. [Check your language profile](docs/customization.md#check-the-driver-language) before using another language.

In the Claude Code prompt, run `/repo-plan`. Here is a fictional example for a project with an HTTP client. Adapt it to your own code.

> A 204 response has no body. Our client tries to parse it as JSON. Return an empty result for 204, keep malformed 200 responses as errors, and add a regression test. Use topic empty-response with branch fix/api/empty-response.

Review the plan at `plans/topics/empty-response.md`. Once the project is ready and the plan is agreed, enter these commands individually in Claude Code.

```text
wt launch empty-response
wt status empty-response
```

The driver creates the worktree. To follow the run, read the current node and any pending decision in status or use the optional wt pane. [Set up a project](docs/getting-started.md) · [Stop, resume or approve a merge](docs/operations.md)

## What earns a merge?

- **Test the test.** For an applicable red check, run the new case against the unfixed code. An import error cannot prove the regression.
- **Look beyond a coverage percentage.** Combine function complexity with coverage, then use mutation to ask whether tests notice changed behavior. [Quality checks](docs/quality.md)
- **Protect the agreement.** Check the plan fingerprint and compare role edits with their permitted scope. [Trust boundaries](docs/security.md)
- **Check the intended behavior.** In a Feature, a reviewer infers behavior from the change without seeing the plan. The Verifier compares that account with the agreed requirements.
- **Check the revision.** Review and test evidence must apply to the revision being integrated. A changed merge result can require another pass.

## Work across several topics

The wt pane shows running graphs separately from planned and queued topics. Select a topic and confirm a guarded action with a second press within five seconds. Two topics can develop in parallel while taking turns at local integration. [Understand the two queues](docs/operations.md#why-a-ready-topic-can-still-be-waiting).

Each parallel test suite can start workers of its own. The [shared reservation ledger](docs/testing-the-harness.md#share-capacity-across-worktrees) accounts for what other suites have already claimed. This is one reason a second suite may start with fewer workers even in a separate worktree.

## Improve the next run

[Read an execution report](ARCHITECTURE.md#inspect-a-run-after-cleanup) to see which checks blocked a change, how often it went back for repair and where a decision needed you. For an Epic, compare the individual Features with the overall result.

If three agents each spend time finding the same fixture, put the answer where the next QA role will read it. Use [project notes](docs/customization.md) for local knowledge. Keep [shared engineering practices](docs/philosophy.md) reusable. During interactive wrap-up, review cost and friction alongside the code you shipped.

## Requirements

- Linux or WSL2 with kernel support for Landlock ABI 3 or later and user namespaces
- For the built-in role adapter and interactive commands, install [Claude Code](https://docs.claude.com/en/docs/claude-code) and sign in. The installer can complete without it. To target another CLI, implement its argument and response handling in a dedicated adapter. See [Driver and role nodes](ARCHITECTURE.md#driver-and-role-nodes).
- Python 3.12 or later, [uv](https://docs.astral.sh/uv/), Git, and a Rust toolchain with Cargo
- bubblewrap (`bwrap`) 0.8.0 or later, not setuid, for sandboxed quality gates
- Optional: systemd user session with cgroup v2 for gate resource limits; Go toolchain for Go repositories and automatic installation of Go-based scanners

## Installation

1. Back up your existing `~/.claude`, then clone this repository as `~/.claude`.
2. Run `bash ~/.claude/install.sh` to activate the root ignore file and check prerequisites. The default command reports missing items. A new clone needs locally built binaries.
3. Review `~/.claude/settings.json` for machine-specific sandbox paths, allowed network domains, model, effort (`effortLevel`, `maxEffortLevel`), and permission mode (`permissions.defaultMode`, `permissions.denyInsteadOfPrompting`).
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

## Further reading

- [Design principles](docs/philosophy.md) and [project customization](docs/customization.md)
- [How the harness is validated](docs/validation.md) and [how we keep the tests practical](docs/testing-the-harness.md)
- [Architecture and source map](ARCHITECTURE.md) and [hook conventions](hooks/RULES.md)
