# Architecture

A topic is a planned change. A run is one execution of its graph. A worktree holds files, a checkpoint holds progress, and a Git revision identifies the code under review. Keeping these identities separate lets a person close a conversation, reopen it and find out what is actually running.

[First topic](docs/getting-started.md) · [Design rationale](docs/philosophy.md) · [Workflow comparison](docs/workflows.md) · [Trust boundaries](docs/security.md)

## Reuse across workflows

```mermaid
flowchart TD
    Feature["Feature · plan and spec review"] --> Shared["Shared QA and development subgraph"]
    Minor["Minor fix"] --> Shared
    Planned["Planned fix · spec planner"] --> Shared
    Hot["Hot fix"] --> Combined["Combined worker subgraph"]
    Shared -->|Feature| Blind["Blind review and verification"]
    Shared -->|Minor or planned fix| Request["Review against request"]
    Combined --> Request
    Blind --> Integration["Integration"]
    Request --> Integration
```

The parent selects the repair scope and review policy. The child owns the checks required to return a completed implementation. This division lets a feature and a minor fix share the same QA boundary without giving their reviewers the same information.

### How an Epic coordinates Features

```mermaid
flowchart TD
    Goal["Original request"] --> PM["PM plans remaining work"]
    PM --> Review["Epic Reviewer checks scope and dependencies"]
    Review -->|Revise| PM
    Review -->|Approved| Child["Run next Feature against current Epic tip"]
    Child --> Merge["Verify merge parents and new tip"]
    Merge -->|More tasks| Child
    Merge -->|Last task| Accept["Review integrated outcome against request"]
    Accept -->|Gap| PM
    Accept -->|Ready| Owner["You inspect the reviewed commit"]
    Owner -->|REVISE| PM
    Owner -->|APPROVE| Done["Accepted on Epic branch"]
```

The [planning graph](driver/epic_flow.py) sends unresolved planning questions to the Flow Judge. If the existing agreement cannot settle a question, the run pauses for you. The [parent graph](driver/epic_tasks.py) also routes acceptance questions through the judge. Only you can give final approval. A revision adds work on top of verified merges, so completed topics stay in the history.

### Run a local Epic

An Epic coordinates several Feature tasks on one local integration branch. In the main checkout, select local integration, check out `epic/reports` and write the request in `plans/topics/reports.md`. Keep that branch checked out and the request unchanged through acceptance. Use the [project setup checks](docs/getting-started.md#1-establish-the-project-baseline) first. In Bash, set the absolute path to your project and define this helper using the default installed wheel directory.

```bash
project=/path/to/project
run_epic() (
    cd "$HOME/.claude" || exit 1
    uv run --offline --no-project --with-requirements deps/requirements.txt \
        --find-links "$HOME/.cache/claude-wheels" python -m driver.epic_run --main "$project" "$@"
)
run_epic start reports
```

Keep the printed run ID. In a shell with the same helper, substitute that ID for `RUN_ID` and choose the command for the current state.

```sh
run_epic status RUN_ID
run_epic answer RUN_ID "Use JSON"
run_epic resume RUN_ID
# Only to retire a stopped run permanently, instead of resuming it
run_epic abandon RUN_ID
```

Start prints the run ID and runs in the foreground. Use `answer` for a pending question or `resume` after a process interruption. The PM proposes independently reviewable tasks. An Epic Reviewer checks their scope and dependencies. For each task a Sonnet Spec Planner works against the latest integrated code, skipping the standalone spec review. The Feature gates, blind review and verification still run. The next task starts only after the driver verifies the merge parents.

If an external commit invalidates the pinned branch tip, inspect the branch and any unfinished worktrees. Use `abandon` only if you want to retire the stopped run. This permanently disables answers and resumes for that run and permits a new start. It preserves the checkpoint, history, branches and worktrees. Reconcile any remaining work before starting again.

At final acceptance, the reviewer checks the integrated result against the original request. Reply with `REVISE Show totals` to request follow-up work or `APPROVE` to accept the reviewed commit. Approval leaves the Epic branch in place. You control integration into the main branch.

### Inspect a run after cleanup

Run these commands from the installed root. The first lists recorded runs, newest update first.

```sh
python3 -m driver.execution_report
python3 -m driver.execution_report RUN_ID
python3 -m driver.execution_report RUN_ID --events
python3 -m driver.execution_report RUN_ID OTHER_RUN_ID --json
python3 -m driver.execution_report RUN_ID --reprice claude-opus-5-5 --json
```

The [Reports API](driver/execution_report.py) reads versioned `<run-id>.history.jsonl` files in the driver state directory. They survive successful cleanup until manually removed. Each row records selected status facts without the prompt, response or raw failure text. Recording starts with new executions and resumes. It cannot reconstruct deleted runs. Use live status to check process liveness. An end event can also mean the graph returned while waiting for input. Check the pending nodes and outcome.

JSON summaries are arrays. The graph lists visits in start order, including retries. Parent times include nested work, so adding all node times double counts it. Timing pairs graph event timestamps by node and task ID within each invocation. Parallel visits may overlap. Usage is captured when the graph returns or raises. During resume, `usage_as_of` identifies the most recent snapshot. Missing usage is null. USD covers priced usage only. Compare runs on the same task and revision before drawing cost conclusions.

Epic reports list distinct Feature runs in `child_runs`. Each child identifies its Epic in `parent_run_id`. The Epic's own usage stays separate from `combined_usage.known_total`, which includes available child usage once per run. Check `combined_usage.missing_runs` before comparing costs. A missing child report leaves a partial total. When a child pauses for a decision, its history records `interrupt` with `needs_decision` in `waiting_for`. Answer through the Epic run ID. The question text stays out of history.

Listing skips unreadable histories and names each file on stderr. Readers ignore an incomplete final line. The next writer removes that fragment before appending.


### Interpret the measurements

Start with the Epic's `tasks` summary. If four Features started and three have complete reports, a first pass on two of those three means two observed successes and one unknown result. Use the reported denominators when comparing runs. The parent records its own planning and acceptance separately. After Epic approval, `priced_usd_per_completed_task` divides combined priced usage, including planning and repairs, by completed Features. Missing histories, missing usage or unpriced messages leave the unit cost null. Costs based on partial process output are lower bounds.

| Question | Where to look | Interpretation |
|---|---|---|
| What blocked the change? | `metrics.advanced.checks` and `--events` | Each completed check has a status. Look up the task ID and node for the attempt. Sequential gates include individual durations. A worktree digest identifies the checked changes before commit. |
| Did the tests detect mutations? | `mutations` inside `advanced` | The score divides caught by caught plus survived. Invalid and timed-out results are counted separately. Repeated evaluations can include reused results. |
| Did a role need repair? | `repairs`, `repeat_visits`, `repair_overrides` | A repair route, a repeat visit and an explicit model override measure different things. A role can resume without changing models. |
| Where was judgment needed? | `judge_outcomes`, `invocations`, `human_decisions` | Judge outcomes describe routing. Answers include routine approvals. Epic decisions distinguish approval from revision. Time between a decision pause and the next invocation includes time away from the keyboard. |
| Which models ran? | `attempts` | Each process records its runtime. Model IDs come from usage events. Effort describes the configured level. A missing model leaves the attempt unattributed. |

A first pass requires an approved, finished Feature with a recorded code review, no unsuccessful checks, no repair or repeat builder visits and no interruption or decision pause. An explicit skip remains visible. The Haiku subset also requires observed Haiku models for both QA and development. Task acceptance and final Epic approval are separate milestones. Older histories without these measurements return null for `advanced`.

Use `--reprice` to hold observed token counts fixed and compare the recorded mix, replacing QA and development only, and replacing every role. Choose a model from `prices.models` in [home defaults](config/home.json). The JSON includes the rate table used at analysis time. Missing history, unknown rates, missing cache-write lifetimes or message totals that disagree with session totals leave the comparison unavailable. This estimate cannot predict how many tokens a single model would use or how much a subscription would cost.

## Trace a request

| Question | Start here | What to follow |
|---|---|---|
| How is a plan interpreted? | [Branch parser](driver/plan_branch.py) and [run entry](driver/minor_fix_run.py) | The topic name and branch select a graph. This entry handles the four standalone workflows. [Epic commands](driver/epic_run.py) coordinate multiple Features. |
| Who decides the next step? | [Shared parent wiring](driver/minor_fix.py) and [feature routes](driver/feature_flow.py) | Parent decisions, review, interruption and integration |
| Who can change a file? | [Role limits](driver/role_limits.py) and [guard](driver/role_guard.py) | Restrictions at launch and comparisons after a role returns |
| What did the checks examine? | [Change sources](driver/change_source.py) and [commit node](driver/commit_node.py) | Test-only inputs, whole-topic inputs and pending edits |
| How does a role report back? | [Adapter](driver/adapter.py) and [node handling](driver/nodes.py) | CLI events, structured results and validated state |
| Can this commit merge? | [Merge facts](driver/local_merge_node.py) and [conditions](driver/merge_checks.py) | Reviewed and checked revisions, target, pending changes and holds |

## Architecture overview

```text
Person and interactive Claude session
  |  /repo-plan, conversation skills; produce an agreed plan
  |  wt launch / queue / status / resume / stop / merge / env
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

The driver defines four standalone workflows in Python, [minor and planned fixes](driver/minor_fix.py), [hot fix](driver/hot_fix.py) and [feature flow](driver/feature_flow.py). They define role order, gate placement, retry and repair routes, and points where a person must decide. The interactive `feature-flow` skill continues to guide conversation-based development outside a driver run.

Minor fix, planned fix and feature flow delegate implementation to the [implementation subgraph](driver/implementation.py). A round can request QA, development, or both. QA edits tests. The driver checks and commits those test changes. Every route checks the topic again, including changes already committed. A CRAP block returns to QA with any pending implementation still uncommitted. The gates run on a [clean export](driver/tested_content.py) of exactly what the commit will hold, so a file git ignores cannot decide a result. The one exception is the package directories a language profile names (`node_modules`): they are [copied from the main checkout](driver/packages.py), which no role can write. After the checks pass, the driver commits any remaining implementation and compares the committed tree with the tested one. The parent runs mutation on the committed change. The minor-fix reviewer sees the original request. A merge conflict keeps its combined index until the merge commit.

A gate that fails to run (a missing binary, a crash, an unreadable report) or a test suite that was skipped where a commit needs it stops the run for the person, never for another role. In the flows with separate QA and development roles such a stop takes three answers ([decisions](driver/decisions.py)): `retry` runs the stopped gates again, `repair qa [note]` and `repair dev [note]` send the stop's reason and the note to that role as a counted round. A hot fix has one worker, so it takes two: `retry` and `repair worker [note]`. A repair leads to a commit or a merge only through the gates of everything it left uncommitted or changed. Any other answer is refused with the valid ones named, and the run keeps waiting. Stops for other reasons take free text.

Planned fix shares the feature planner and question routing. After planning, it follows the minor fix implementation and review path. The reviewer receives the original request. Spec review, blind review and the verifier belong to feature flow.

Hot fix runs one Opus worker for diagnosis, regression tests and implementation. Security, static analysis, the test suite with coverage, and CRAP run before the driver commits the combined change. A quality block returns to that worker. All three fix flows run mutation and independent code review against the original request. Hot fix routes test and implementation findings back to the same worker. A decision the graph cannot resolve waits for a person.

Feature flow first has the spec planner write a test plan and the spec reviewer check it against the feature plan. Open questions return to the planner with answers. Feature code review remains blind to the plan. The reviewer infers a specification from the change and the verifier compares it with the approved plan. If a merge changes HEAD, the new commit must pass the merge gates, review, and verification again. Finish existing feature and minor-fix runs with the driver version that started them before upgrading. The driver rejects checkpoints with missing or incompatible graph versions. All parents synchronously checkpoint child steps before the next role starts.

## What survives a restart?

The [worktree lifecycle](driver/worktree_life.py) establishes the copied plan and its fingerprint. The driver records [role budgets](driver/budgets.py) and persists progress through the [state store](driver/store.py). A status report is useful for observation. The checkpoint determines where execution can resume.

When diagnosing a stopped run, first identify the active run, then its pending node and the revision in the worktree. A graph can have completed steps with uncommitted work still present. See [operations](docs/operations.md) before intervening.

## Recovering at a commit boundary

A run can stop after Git records a commit but before the next graph state is durable. Replaying a commit blindly would risk duplicating work. The [commit node](driver/commit_node.py) can identify its own named commit by the run, node and round trailers on HEAD. That check covers a specific side effect. It does not make arbitrary shell commands safe to replay.

| Question | Authoritative evidence |
|---|---|
| Where should execution continue? | The graph checkpoint for this run and the compatible graph version |
| What did the driver last report? | The atomically replaced [status record](driver/run_status.py) |
| Is that process still alive? | [Process control](driver/run_control.py) checks the PID and process start time to distinguish reuse. |
| What code is actually present? | Git HEAD, index and worktree, compared with the recorded checks |
| Who has the next merge turn? | The main checkout's [merge queue](driver/merge_queue.py) |

This division lets a status query stay cheap. It can read a small file and check process identity without importing LangGraph or opening a checkpoint for execution.

## What local integration checks

The [local merge node](driver/local_merge_node.py) collects facts. The [merge checks](driver/merge_checks.py) evaluate them. This split makes it possible to test a missing review or moved branch without building a repository for every combination.

- **Project and target.** Check project policy, the main checkout's branch, target containment and outstanding worktree edits.
- **Human review.** Configured paths and newly added URLs can require a decision. A hold is distinct from a failed suite.
- **Revision.** Tests must cover the current HEAD. The review check separately evaluates the recorded verdict and changes since that review. It allows a narrow documentation-only case and recognizes a recorded judge override of findings.
- **Acceptance.** Planned data and verifier steps require their own successful outcomes when applicable.
- **Environment tests.** A topic that adds or changes a marked test needs the person's approval and a passing run of both sides for this HEAD. One that takes a marked test out needs the approval alone. A person's review of a held merge does not lift this.

See [two topics reaching integration](docs/operations.md#why-a-ready-topic-can-still-be-waiting) for an example.

## Components

### Driver and role nodes

The Python driver in [`driver/`](driver/) builds and runs LangGraph flows. It owns checkpoints, budget snapshots, node transitions, interruptions, run status, role dispatch, and merge coordination. Role prompts are assembled for individual graph nodes; each role invocation is a bounded CLI process, and the graph determines the next step.

[`driver/adapter.py`](driver/adapter.py) builds Claude Code arguments and converts stream events into role results. Installing the framework does not require a Claude Code account. Running the included role adapter requires an authenticated Claude Code CLI. To integrate another executor, implement its argument builder and output normalization, wire it into the role runner, and validate its filesystem grants and report handling. A command name alone cannot translate between CLI protocols.

QA, developer, hot fix worker, reviewer, flow-judge, and optional verification nodes have distinct prompts and bounded transitions. The graph's definition determines which roles and gates run. A missing, malformed, or unknown role result cannot be treated as approval.

### Hooks and worktree controls

Hook registrations in [`hooks/lib/hook_entries.py`](hooks/lib/hook_entries.py) connect Claude Code events to guards, recorders, and gate checks. [`hooks/worker/worker-control.py`](hooks/worker/worker-control.py) forwards typed `wt` commands to the driver.

The pane discovers runs through thread markers in the main checkout's Git directory. The driver uses the run ID as the LangGraph thread ID. Only running graphs appear as tabs. The pane also shows plans, queued topics and pending decisions. Queue status reuses driver observations within one poll. The scheduler reads fresh status before starting work.

### Environment tests

Some tests need a sandbox inside the sandbox, which no gate gives. [`environment_node.py`](driver/environment_node.py) stops the run for them: after a QA round for the approval, and in the `environment_gate` node before the merge for the run. The need is worked out from Git every time ([`environment_cases.py`](driver/environment_cases.py)), so the stop, the run and the merge check cannot disagree about it. [`environment_run.py`](driver/environment_run.py) runs both sides in [`environment_sandbox.py`](driver/environment_sandbox.py) and writes the record. [`verification_modes.py`](driver/verification_modes.py) holds the table of modes, the verdict of a case and what an approval is bound to. It knows nothing about environments, so another check can use it. See [how to use them](docs/quality.md#tests-that-need-an-environment) and [what they open](docs/security.md#the-sandbox-of-the-environment-tests).

### Role-change guard

[`driver/role_guard.py`](driver/role_guard.py) snapshots repository state around QA, developer, and reviewer nodes, then compares the snapshots against role-specific path rules. Reviewer changes are prohibited; QA and developer have separate allowed path classes. A hot fix worker may edit both tests and production code. Test and gate settings (`qaConfig`), Git refs and protected project settings remain guarded for every role, and a repository nested in the worktree is refused for every role. It reads protected path policy from the committed project configuration at the applicable base. Findings route through graph state and failure/decision edges.

### Git trust boundary

A role can write its worktree, so [`driver/git.py`](driver/git.py) is the one place the driver starts Git. Before each call it holds the `.git` pointer to the main checkout's own registration and the target record to its creation-time text, and it refuses a repository put at a submodule path. Settings that start programs, such as `core.fsmonitor` and external diffs, are off. The owner's filters, commit hooks, credentials and signing keep working. Every base commit comes from the target the topic recorded.

### Quality and security gates

Minor fix, planned fix and feature check QA changes with security and static gates before development. Hot fix checks the combined change. The static gate judges the whole branch, so the QA stage splits its findings by file. Findings in test files go back to QA. Findings in other files go to the developer after the tests are committed. A finding that names no usable file still blocks QA. See [quality evidence](docs/quality.md) for red checks, skipped results and mutation. The lint gate produces static facts. The driver combines those facts with the coverage report to calculate CRAP scores. The facts mark the files that the guard file at the diff base names as test code or test configuration. CRAP and mutation leave those files out. Mutation scanning applies a separate deadline to each mutant. The graph routes failed checks to repair or a decision point.

The Python driver invokes Rust gate binaries built locally by the installer. Rust gates use `hooks/lib/gate-runner-core/` for sandboxed commands. Python tools use [`hooks/lib/qg_common.py`](hooks/lib/qg_common.py). Bubblewrap isolates files and networking. Optional cgroups limit resource use. The driver sets no total time limit on a gate program, the real-data checks included: each check has its own limit, and `wt stop`, an interrupt or the end of the driver ends the gate with its children.

[`hooks/tools/build-gates.py`](hooks/tools/build-gates.py) builds the four gate binaries and the related-tests tool from locked Cargo manifests. The binaries are local build products. See [Installation](README.md#installation) for cache preparation.

### Parallel work on one host

Topic worktrees isolate files. Test processes still compete for the same CPU and memory. The [reservation ledger](docs/testing-the-harness.md#share-capacity-across-worktrees) coordinates participating launchers across topics. Optional cgroups limit actual gate process usage. These controls address different stages of execution.

### State, events, and reports

LangGraph checkpoints and driver run status are the durable record of a topic run. Hook state and event records remain separate: hook state is stored under `.hook-only/` (or a registered home-level state location), and the event stream records facts that occurred. Schemas, writers, retention, and paths are defined by the registries and shared helpers described in [`hooks/RULES.md`](hooks/RULES.md).

The driver validates role reports and records their outputs in graph state. Each node can supply evidence for later checks. Only graph transitions can advance a run to a merge.

### Worktree and merge coordination

The driver coordinates local integration through the [merge queue](driver/merge_queue.py). See [local checks](#what-local-integration-checks) for eligibility and [operations](docs/operations.md) for holds and PR handoff.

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

Claude Code launches directly. Its native sandbox confines Bash commands. Tool permissions govern built-in file access. The CLI process itself runs with the user's access. Keep the home settings in place. The driver supplies role-specific settings for Git metadata, read-only review, scoped planning edits and each role's own scratch space, apart from the temp directory of ordinary sessions. A planning role uses explicit file permissions for its edits and a read-only Bash worktree.

The driver uses its regular uv cache. Sessions and roles read the wheels downloaded by the installer. uv builds its own cache in each session or role directory. Sandboxed gate commands read the same wheels, mounted read-only, and use their private temporary directory for uv writes. Package versions come from `deps/uv.lock` through `deps/requirements.txt`, with hashes. `lint-gate` starts each native linter in the gate sandbox with the checkout read-only, a private `/tmp` and scratch directory, and Landlock rules (ABI 3 or newer) inside it. Red checks run in the gate sandbox with only their temporary copy and a private `/tmp` writable, under the Landlock read paths of a role. The driver does not wrap Claude Code in another mount namespace or Landlock domain.

## Limitations

- Hooks can enforce only conditions exposed by Claude Code events and their registered inputs. Graph-level flow decisions belong to the driver.
- Linux or WSL2 with bubblewrap, uv, and Git is required for the documented runtime. Resource limits through cgroups require a systemd user session with cgroup v2.
- Real-data verification is available only when a topic has a verification specification.
- An Epic task cannot approve or run environment tests; it stops and waits. Run it as a topic of its own.
- Mutation results and static metrics are evidence for review, not substitutes for review judgment.
- Local mode may merge automatically after configured conditions pass. Use PR mode or configured holds when a person must inspect changes before integration.

## Extending

- Hook, state, event, report, settings, and Markdown conventions: [`hooks/RULES.md`](hooks/RULES.md).
- Hook registrations: [`hooks/lib/hook_entries.py`](hooks/lib/hook_entries.py) and [`settings.json`](settings.json).
- Hook artifact generation and static checks: [`hooks/tools/new-artifact.py`](hooks/tools/new-artifact.py), [`hooks/tools/conformance.py`](hooks/tools/conformance.py), and [`hooks/tools/config-inventory.py`](hooks/tools/config-inventory.py).
- Gate language definitions: [`hooks/lib/qg_langs.json`](hooks/lib/qg_langs.json); project gate commands use repository configuration.

### Optional Landlock gate profile

The shared gate launcher can add Landlock inside its bubblewrap namespace. Bubblewrap still owns network isolation, hidden paths, protected mounts, and the limit on user namespaces (`--disable-userns`, fixed in `gate-runner-core/src/sandbox.rs` and `qg_common.py`; only the sandbox of the [environment tests](#environment-tests) leaves it out), and the seccomp filter (`gate-runner-core/src/seccomp.rs`) owns the denied system calls and the allowed socket families, with or without a pin. The OpenCode builder's sandbox runs under the same filter, with the differences `gate_sandbox` names for it (`seccomp_opencode_*`). With a pin configured, the gate verifies launcher bytes before starting a gate command and binds the verified copy read-only. The launcher starts the target only after Landlock reports `FullyEnforced` with `no_new_privs`. Installation errors, a pin mismatch, incompatible kernel rights, or launcher failures are recorded as a command that could not start.

The source and lockfile live in `hooks/lib/gate-sandbox/`. Build the launcher from the reviewed source with the approved toolchain and registry cache prepared by the user. Use an external Cargo output directory and link the launcher statically so the target environment cannot load code into it before confinement.

Set `gate_sandbox.landlock_launcher_sha256` in `config/local.json` (not included in the public version) to opt in. The empty default keeps the existing bubblewrap gate profile. Rebuild and update the pin together when updating the launcher.

### Security gate

The security gate scans an explicit path or Git revision range. It reports original paths for files scanned in a private scratch directory. Tool errors and malformed reports fail the check. Review each scanner’s result. A warning about a skipped scan means the driver may continue without that scan.

Both forms read a symlink the way Git stores it: as the text that says where it points. The gate never follows one, so a link to a missing file or to a file outside the repository is scanned like any other. A path that goes through a link is refused, and an entry that changes during the scan is an error. Gitleaks looks for secrets in the text and in the link's name. Semgrep does not read the text as source code, and the report's notes name the link. A link with the name of a configured dependency list is an error for the scanner that reads such lists, because nobody read the list behind it.

The installer checks for Gitleaks, Semgrep Community Edition, OSV-Scanner, cargo-audit and GuardDog. The `security_gate.tools` configuration maps each engine to its executable.

### Lint gate

The lint gate runs configured language tools and the static checks described in [`hooks/gates/lint-gate/RULES-CHECKED.md`](hooks/gates/lint-gate/RULES-CHECKED.md). That file records manually checked rules, pins, and coverage limitations; it is documentation, not runtime configuration. Its recorded probe results should be changed only when those probes are rerun.
