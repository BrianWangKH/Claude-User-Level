# What a passing check tells you

A suite can pass without exercising a changed branch. It can also execute that branch without checking the result. Claude Home asks separate questions at different stages.

| Question | Evidence | What to inspect |
|---|---|---|
| Could this test catch the original defect? | [Red check](../driver/red_check.py) | A selected case fails by assertion against the base. |
| Is the change acceptable to the configured scanners? | [Security](../driver/security_gate.py) | Findings, tool errors and explicit skips |
| How complex is the changed code? | [Static analysis](../driver/static_gate.py) | Function facts and applicable limits |
| What executed? | [Suite and coverage](../driver/coverage_gate.py) | Failed tests, missing targets and line counts |
| Is that coverage adequate for the complexity? | [CRAP](../driver/crap_gate.py) | Function risk and changed lines missed |
| Would the tests catch a different implementation? | [Mutation](../driver/mutation_gate.py) | Which sampled changes survived |
| Did we implement the agreement? | [Review](../driver/code_reviewer_node.py) and [verification](../driver/verify_gate.py) | Behavior, maintainability and any planned real-data checks |

## Read a red result carefully

The split QA and development flows can require a red check. Hot fix has no automatic red check. For hot fixes, request the failure on the original code and the passing result after repair. A missing test command or executable can produce a skip, which provides no regression evidence. See [language selection](customization.md#check-the-driver-language).

For a supported regression check the driver puts the selected test files over a temporary copy of the base. A test that passes there cannot distinguish the fix. Collection errors, import failures and missing results cannot establish the required assertion failure. Check the failure message as well. An assertion can fail for the wrong reason.

## Why one coverage target is insufficient

For a judged function with cyclomatic complexity C and coverage fraction f, the score is `C² × (1 − f)³ + C`. At 60% coverage, C = 2 scores 2.256 and C = 10 scores 16.4. Both are below the default maximum of 30. At 20% coverage the same C = 10 function scores 61.2 and exceeds that limit. A project can override `limits.crap_max` in its quality configuration. Even at full coverage the score cannot drop below C. If C alone exceeds the allowed score, adding tests alone cannot solve the problem.

The gate also checks unexecuted changed lines and handles missing measurements separately. A low function score cannot excuse every missed change. The split implementation graph returns a CRAP block to QA before paying for mutation and review. If repair needs a design change, surface it.

## Check the agreement at two scales

In a Feature, the blind reviewer infers behavior from the change without seeing the plan. The Verifier compares that account with the plan. Agreement can still miss a case both descriptions omit.

An Epic adds a final check across merged Features. Pick one example that crosses a task boundary, such as a value produced by one task and exported by another. Inspect the result against the original requirement before approving the reviewed commit.

## Read the whole report

Mutation plans sample changes on executed lines. A survivor can reveal a missing assertion or a behaviorally equivalent change. Inspect the case before deciding what to repair. Passing the sample says nothing about unsampled changes.

Distinguish an explicit skip from a pass. An unavailable mutation command can produce a documented skip. The implementation graph stops if its coverage suite is skipped. A tool error means the expected evidence could not be produced.
