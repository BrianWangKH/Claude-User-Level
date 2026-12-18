# Architecture

## Purpose and placement

The installed tree contains the Claude Code home runtime and the development tools available to it. Its files live under the home root, and paths in configuration and documentation are relative to that root. Public releases use the same installed-home tree and omit configured verification-only and private-data paths.

LangGraph runs the topic lifecycle. Conversation skills support interactive planning and development.

## Architecture overview

```text
Person and interactive Claude session
  |  /repo-plan, conversation skills; produce an agreed plan
  |  wt launch / queue / status / resume / stop / merge
  v
Hook command bridge --------------------------> LangGraph driver
  |                                               |
  | event hooks and guards                       | checkpointed graph and run status
  |                                               v
  |                                      role prompts and subprocesses
  |                                      QA / developer / review / gates
  |                                               |
  +---- state, event and guard records <----------+
                                                  |
                                         local merge or PR handoff
```

`wt` is a thin control interface. `wt launch` asks the driver to create the branch and worktree from the plan; the driver advances the graph from its checkpoint. `wt status` reads driver run state. `wt resume` resumes or answers a waiting run, and `wt stop` stops the run. Queue operations are helper code around driver launches and merge ordering.

The two active flow definitions are the minor-fix driver and the feature-flow blueprint. They define role order, gate placement, retry and repair routes, and points where a person must decide. The interactive `feature-flow` skill continues to guide conversation-based development outside a driver run.

## Components

### Driver and role nodes

The Python driver in [`driver/`](driver/) builds and runs LangGraph flows. It owns checkpoints, budget snapshots, node transitions, interruptions, run status, role dispatch, and merge coordination. Role prompts are assembled for individual graph nodes; each role invocation is a bounded CLI process, and the graph determines the next step.

[`driver/adapter.py`](driver/adapter.py) builds Claude Code arguments and converts stream events into role results. Installing the framework does not require a Claude Code account. Running the included role adapter requires an authenticated Claude Code CLI. To integrate another executor, implement its argument builder and output normalization, wire it into the role runner, and validate its filesystem grants and report handling. A command name alone cannot translate between CLI protocols.

QA, developer, reviewer, flow-judge, and optional verification nodes have distinct prompts and bounded transitions. The graph's definition determines which roles and gates run. A missing, malformed, or unknown role result cannot be treated as approval.

### Hooks and worktree controls

Hook registrations in [`hooks/lib/hook_entries.py`](hooks/lib/hook_entries.py) connect Claude Code events to guards, recorders, and gate checks. [`hooks/worker/worker-control.py`](hooks/worker/worker-control.py) forwards typed `wt` commands to the driver.

The pane discovers runs through thread markers in the main checkout's Git directory. The driver uses the run ID as the LangGraph thread ID. Only running graphs appear as tabs. The pane also shows plans, queued topics and pending decisions. Queue status reuses driver observations within one poll. The scheduler reads fresh status before starting work.

### Role-change guard

[`driver/role_guard.py`](driver/role_guard.py) snapshots repository state around QA, developer, and reviewer nodes, then compares the snapshots against role-specific path rules. Reviewer changes are prohibited; QA and developer have separate allowed path classes. It reads protected path policy from the committed project configuration at the applicable base. Findings route through graph state and failure/decision edges.

### Quality and security gates

Both flows check QA changes with security and static gates before development. The lint gate produces static facts. The driver combines those facts with the coverage report to calculate CRAP scores. Mutation scanning applies a separate deadline to each mutant. The graph routes failed checks to repair or a decision point.

The Python driver invokes Rust gate binaries built locally by the installer. Rust gates use `hooks/lib/gate-runner-core/` for sandboxed commands. Python tools use [`hooks/lib/qg_common.py`](hooks/lib/qg_common.py). Bubblewrap isolates files and networking. Optional cgroups limit resource use.

[`hooks/tools/build-gates.py`](hooks/tools/build-gates.py) builds the four gate binaries and the related-tests tool from locked Cargo manifests. The binaries are local build products. See [Installation](README.md#installation) for cache preparation.

### State, events, and reports

LangGraph checkpoints and driver run status are the durable record of a topic run. Hook state and event records remain separate: hook state is stored under `.hook-only/` (or a registered home-level state location), and the event stream records facts that occurred. Schemas, writers, retention, and paths are defined by the registries and shared helpers described in [`hooks/RULES.md`](hooks/RULES.md).

The driver validates role reports and records their outputs in graph state. Each node can supply evidence for later checks. Only graph transitions can advance a run to a merge.

### Worktree and merge coordination

The driver records the approved plan and run inputs used by the flow. Role processes work in the topic worktree under the configured Claude and gate sandboxes. The role guard detects changes outside each role's allowed paths.

Local mode uses the driver's merge stage and checks recorded graph facts, Git state, and configured hold conditions before merging. A held merge can be resumed or approved through the `wt` controls. PR mode leaves publication and final integration to a person. Hook scripts do not perform automatic topic merges.

### Configuration and tools

[`config/home.json`](config/home.json) contains installed runtime defaults; machine-local overrides live in the ignored `config/local.json` (not included in the public version). [`config/registry/`](config/registry/) defines state kinds, events, environment variables, and rule vocabularies. [`config/homeconfig.py`](config/homeconfig.py) is the shared configuration reader.

The driver reads project-specific gate commands and settings from the target repository.

## Trust boundaries

| Boundary | Capability | Control |
|---|---|---|
| Interactive Claude session | Use the tools granted to the interactive session | Claude Code permissions, hooks, and sandbox settings |
| LangGraph role tools | Restrict worktree edits and protect shared runtime files | Claude Code applies its native tool permissions and Bash sandbox. Other executors use the configured Landlock grants. |
| Role process and topic worktree | Detect role changes outside its allowed path classes | `driver.role_guard.roleSnapshotNode` and `driver.role_guard.roleCompareNode` take before/after snapshots and enforce the graph's role path policy. This post-run change check is separate from filesystem isolation. |
| Gate command | Run tests and scanners against the requested input | Shared sandbox launcher, configured process limits, and fail-closed launch behavior |
| Hook | Read event input and perform its registered guard or record action | Shared hook I/O and failure policy; hook registry and settings |
| Driver state | Persist graph checkpoints and run status | Driver state paths and persistence code; hook state remains a separate registered store |
| Machine-local configuration | Override runtime defaults on that machine | The owner controls local settings; safety-sensitive loosenings are surfaced by configuration handling |

### Role filesystem isolation

Claude Code launches directly. Its native sandbox confines Bash commands. Tool permissions govern built-in file access. The CLI process itself runs with the user's access. Keep the home settings in place. The driver supplies role-specific settings for Git metadata, read-only review, scoped planning edits and topic scratch space. A planning role uses explicit file permissions for its edits and a read-only Bash worktree.

The driver uses its regular uv cache. Sessions and roles read the wheels downloaded by the installer. uv builds its own cache in each session or topic directory. Sandboxed gate commands use their private temporary directory for uv writes. Native lint and red checks use separate temporary directories and Landlock ABI 3 or newer. The driver does not wrap Claude Code in another mount namespace or Landlock domain.

## Limitations

- Hooks can enforce only conditions exposed by Claude Code events and their registered inputs. Graph-level flow decisions belong to the driver.
- Linux or WSL2 with bubblewrap, uv, and Git is required for the documented runtime. Resource limits through cgroups require a systemd user session with cgroup v2.
- Real-data verification is available only when a topic has a verification specification.
- Mutation results and static metrics are evidence for review, not substitutes for review judgment.
- Local mode may merge automatically after configured conditions pass. Use PR mode or configured holds when a person must inspect changes before integration.

## Extending

- Hook, state, event, report, settings, and Markdown conventions: [`hooks/RULES.md`](hooks/RULES.md).
- Hook registrations: [`hooks/lib/hook_entries.py`](hooks/lib/hook_entries.py) and [`settings.json`](settings.json).
- Hook artifact generation and static checks: [`hooks/tools/new-artifact.py`](hooks/tools/new-artifact.py), [`hooks/tools/conformance.py`](hooks/tools/conformance.py), and [`hooks/tools/config-inventory.py`](hooks/tools/config-inventory.py).
- Gate language definitions: [`hooks/lib/qg_langs.json`](hooks/lib/qg_langs.json); project gate commands use repository configuration.

### Optional Landlock gate profile

The shared gate launcher can add Landlock inside its bubblewrap namespace. Bubblewrap still owns network isolation, hidden paths, and protected mounts. With a pin configured, the gate verifies launcher bytes before starting a gate command and binds the verified copy read-only. The launcher starts the target only after Landlock reports `FullyEnforced` with `no_new_privs`. Installation errors, a pin mismatch, incompatible kernel rights, or launcher failures are recorded as a command that could not start.

The source and lockfile live in `hooks/lib/gate-sandbox/`. Build the launcher from the reviewed source with the approved toolchain and registry cache prepared by the user. Use an external Cargo output directory and link the launcher statically so the target environment cannot load code into it before confinement.

Set `gate_sandbox.landlock_launcher_sha256` in `config/local.json` (not included in the public version) to opt in. The empty default keeps the existing bubblewrap gate profile. Rebuild and update the pin together when updating the launcher.

### Security gate

The security gate scans an explicit path or Git revision range. It reports original paths for files scanned in a private scratch directory. Tool errors and malformed reports fail the check. Review each scanner’s result. A warning about a skipped scan means the driver may continue without that scan.

The installer checks for Gitleaks, Semgrep Community Edition, OSV-Scanner, cargo-audit and GuardDog. The `security_gate.tools` configuration maps each engine to its executable.

### Lint gate

The lint gate runs configured language tools and the static checks described in [`hooks/gates/lint-gate/RULES-CHECKED.md`](hooks/gates/lint-gate/RULES-CHECKED.md). That file records manually checked rules, pins, and coverage limitations; it is documentation, not runtime configuration. Its recorded probe results should be changed only when those probes are rerun.
