# Choose a workflow

A plan answers what should change. For a standalone topic, the branch prefix selects one of the four graphs below. An [Epic](#when-to-use-an-epic) coordinates multiple Features through a separate command. A planning class such as logic or wiring describes the work. The class alone cannot select a graph.

| Decision | Minor fix | Planned fix | Hot fix | Feature |
|---|---|---|---|---|
| Branch prefix | fix | plannedfix | hotfix | feature |
| Starting information | Defined repair | Defined repair with several cases | Reproducible symptom | Agreed new behavior |
| Test design | QA | Spec planner, then QA | Worker | Spec planner and spec reviewer, then QA |
| Implementation | Developer | Developer | Same worker | Developer |
| Automatic red check | When required for QA cases | When required for QA cases | None | When required for QA cases |
| Normal commits | Tests, then implementation | Tests, then implementation | Combined | Tests, then implementation |
| Reviewer sees | Original request | Original request | Original request | Change without the plan |
| Final comparison | Review against request | Review against request | Review against request | Verifier compares inferred behavior with plan |

## When to use an Epic

Suppose users need to download a report and get the same totals they see on screen. One Feature can be enough if the screen already exposes the calculation. If the calculation lives inside the view, an Epic can first extract it while preserving the screen, then add the download against that shared code. After the first merge the screen still works, even if the download has to wait.

The Epic PM describes the outcome, dependencies and decisions each task needs. The Epic Reviewer checks whether the boundaries make sense and whether the added complexity earns its keep. Each task gets a self-contained plan. Its Spec Planner sees the actual code left by earlier merges.

| Decision | Standalone Feature | Feature inside an Epic |
|---|---|---|
| Who reviews the plan? | Spec Reviewer checks the case plan | Epic Reviewer checks the task split up front. The child skips the separate Spec Reviewer. |
| Who checks the implementation? | Blind code reviewer and Verifier | Same gates, blind review and verification for every task |
| Where does the result land? | Project integration target or PR handoff | Local Epic branch, one verified merge at a time |
| What remains after the last task? | Inspect the Feature result | Epic Reviewer checks the original outcome across tasks. You approve the exact revision or request changes. |

For the report example, each task could pass in isolation while the download applies different rounding. Check the two totals on the same input at final acceptance. [Run an Epic](../ARCHITECTURE.md#run-a-local-epic) when you can keep its integration branch dedicated to that work.

## When handoffs pay for themselves

For a known repair, give QA and development separate scopes. They can use smaller models with narrower instructions. Each handoff costs time, and both roles may have to understand the same code. Hot fix spends more per model call to keep diagnosis, test design and repair in one context. Actual cost and latency depend on the task.

Choose `plannedfix/api/empty-response` when the expected behavior is clear but several cases interact. The spec planner identifies cases, behavior to preserve and existing helpers. It routes unresolved questions through the flow judge before QA starts. The developer receives both the request and the test plan. A repair goes back to the relevant builder without repeating planning. The code reviewer checks the original request independently.

To use a local model, [assign QA and developer to OpenCode](customization.md#route-qa-and-development-through-opencode-v2). The branch selects the workflow. Runtime profiles select the builders across workflows. Without an override, Claude remains the default. For a comparison with hot fix, use independent disposable checkouts at the same revision. Both workflows follow the normal integration policy and can merge automatically in local mode.

For a feature, a spec planner first turns requirements into testable cases. It also leaves developer notes: the behaviour that must not change, where each rule lands and the code to reuse. A spec reviewer checks that plan, and the developer is given both the feature plan and the test plan. Questions can return to planning before code is written.

## Inside a split implementation round

```text
QA requested  -> guard edits -> red when required -> security -> static -> commit tests
Dev requested -> guard edits
Every route   -> security -> static -> suite with coverage -> CRAP
              -> commit pending implementation -> return to parent
Parent        -> mutation -> independent review -> resolve findings
```

The [implementation graph](../driver/implementation.py) accepts QA, development or both. A development-only repair skips the QA stage. A QA-only round still checks the whole topic, including changes already committed.

QA can change only test files, so the static gate before the tests' commit blocks QA only for findings in those files. A finding in another file is recorded with the gate result as deferred, which is not a pass. The tests are committed and the developer runs next with the finding in the prompt, even in a QA-only round. The developer's static gate judges the whole topic, so the finding must be gone before the implementation commit. The QA checks of a merge conflict round follow the same rule. A gate error, or a finding that can't be tied to a file, holds up QA as before.

A rewritten test may pass before the change. See [tests that pass before the change](quality.md#tests-that-pass-before-the-change).

Suppose a coverage repair adds a test for malformed JSON. If that test exposes a swallowed error, the developer can fix it without asking QA to rewrite the test. When CRAP asks for more coverage, the pending implementation stays in the checkout while QA works. Mutation waits until the implementation round succeeds.

Hot fix has no automatic red check against the base. The [hot fix graph](../driver/hot_fix.py) routes both kinds of repairs to its worker. It runs security, static analysis, the suite with coverage and CRAP before a combined commit. An independent reviewer follows mutation. A broken scanner needs attention, not another speculative edit.

## After implementation

The first mutation pass samples changes before review. A reviewer can propose additional mutations that target a specific risk. For example, changing a status comparison from exactly 204 to every successful response tests whether the suite distinguishes those cases.

```mermaid
flowchart TD
    Commit["Implementation committed"] --> Sample["Sampled mutation"]
    Sample --> Review["Independent review"]
    Review -->|Findings| Judge["Flow Judge"]
    Judge -->|Repair required| Fix["Repair and rerun checks"]
    Fix --> Sample
    Review -->|Approved, follow-ups resolved| Mutants["Run reviewer mutations if proposed"]
    Mutants -->|Survivors| Judge
    Mutants -->|Feature| Verify["Planned data checks and verifier"]
    Verify --> Target["Integrate target branch"]
    Mutants -->|Fix| Target
    Target -->|HEAD changed| Recheck["Recheck merged code"]
    Recheck --> Sample
    Target -->|Stable feature| Finish["Local merge checks or PR handoff"]
    Target -->|Stable fix| Data["Planned data checks"]
    Data --> Finish
```

This shows the approval path and selected repair loops. Decisions can also defer follow-ups or wait for a person. A fix can have a scripted data check without a separate verifier role.

## Why hide the plan?

```mermaid
flowchart LR
    Plan["Approved plan"] --> Build["Implementation"]
    Build --> Diff["Code and tests"]
    Diff --> Blind["Blind reviewer"]
    Blind --> Inferred["Inferred behavior"]
    Inferred --> Compare["Verifier"]
    Plan --> Compare
```


Imagine a feature that should accept empty 204 responses. A reviewer reading only the change might infer that *every* empty successful response is accepted. The verifier can compare that account to the narrower agreement. A reviewer primed with the desired answer might overlook the distinction.

The [feature graph](../driver/feature_flow.py) separates this comparison from optional checks on real data. A skipped data check can still lead to the verifier. Blind review limits supplied context. Test names and implementation details can still suggest intent.

## Follow one fix through a failed review

Consider the [fictional HTTP client](getting-started.md#2-agree-on-the-smallest-useful-change). The task is to handle 204 without changing how malformed 200 responses behave.

| Step | What happened | What the next step needs |
|---|---|---|
| QA | A new 204 case fails on the original client. | The failing assertion and test change must survive the QA checks. |
| Development | The client now returns early for 204. The implementation checks pass. | The driver can commit the implementation and ask for independent evidence. |
| Review | The reviewer notices the suite would still pass if someone swallowed every JSON parse error. | A request for a test-only repair can go back to QA. |
| QA repair | A malformed 200 case now protects the existing error contract. | Recheck the whole topic even though only tests changed. |
| Outcome | If the assertion passes, no implementation edit is needed. If it reveals a bug, development can resume directly. | Review the resulting change before integration. |

This is an example of a possible route. The actual route depends on the findings and the decision recorded by the parent. A new test for behavior that already worked before the fix has a different purpose from the original failing regression case.

## Who decides next?

A role can report a blocker without deciding who should resolve it. The parent graph owns that choice. The analogy to `throw` and `catch` describes how responsibility moves up the graph. The driver implements it with structured results, conditional edges and checkpointed interrupts.

```mermaid
flowchart TD
    Request["Role reports a blocker"] --> Parent{"Parent graph"}
    Parent -->|Delegable question| Judge["Flow Judge reads plan and evidence"]
    Parent -->|Human decision required| Wait["Pause for a person"]
    Judge -->|Repair within scope| Repair["Graph routes the repair"]
    Judge -->|Unresolved or outside scope| Wait
    Wait -->|Answer and resume| Resume["Continue from the checkpoint"]
```

The judge is read-only. It can recommend a route within the choices the parent accepts. A person can also be reached directly, for example when a local merge is held. The driver bounds judge calls so that unresolved questions cannot circulate indefinitely.

Consider three outcomes from the HTTP client example.

| Evidence | Who acts | Why |
|---|---|---|
| The CRAP gate blocks the split implementation round. | The graph routes it to QA. | The repair destination is already defined. |
| Review finds that the patch also changes retry behavior. | The [Flow Judge](../agents/flow-judge.md) can compare the finding with the agreed scope. | A regression introduced by the patch needs repair. An unrelated pre-existing improvement may belong in the backlog. |
| The plan leaves two incompatible public behaviors open. | The judge can ask the person to decide. | Neither a green suite nor a reviewer preference establishes the intended contract. |

The [judge node](../driver/flow_judge_node.py) accepts a limited set of answers for each decision kind. Recording a follow-up does not dispatch a repair. A required fix sends work back through the relevant checks.

A child can return a decision request. The parent can route it to the flow judge or surface it to a person. A role cannot grant itself a merge. If integration changes the revision, expect renewed checks and review. See [operations](operations.md).
