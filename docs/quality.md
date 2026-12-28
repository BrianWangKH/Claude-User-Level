# What a passing check tells you

A suite can pass without exercising a changed branch. It can also execute that branch without checking the result. Claude-User-Level asks separate questions at different stages.

| Question | Evidence | What to inspect |
|---|---|---|
| Could this test catch the original defect? | [Red check](../driver/red_check.py) | A selected case fails by assertion against the base. |
| Can a test that already passes fail at all? | [Green cases](../driver/green_proof.py) | A named change of the code that turned it red |
| Is the change acceptable to the configured scanners? | [Security](../driver/security_gate.py) | Findings, tool errors and explicit skips |
| How complex is the changed code? | [Static analysis](../driver/static_gate.py) | Function facts and applicable limits |
| What executed? | [Suite and coverage](../driver/coverage_gate.py) | Failed tests, missing targets and line counts |
| Is that coverage adequate for the complexity? | [CRAP](../driver/crap_gate.py) | Function risk and changed lines missed |
| Would the tests catch a different implementation? | [Mutation](../driver/mutation_gate.py) | Which sampled changes survived |
| Did we implement the agreement? | [Review](../driver/code_reviewer_node.py) and [verification](../driver/verify_gate.py) | Behavior, maintainability and any planned real-data checks |

## Read a red result carefully

The split QA and development flows can require a red check. Hot fix has no automatic red check. For hot fixes, request the failure on the original code and the passing result after repair. See [language selection](customization.md#check-the-driver-language).

The check is skipped, and the run goes on, when the language has no red-check settings or nothing that lists its test cases, or when a program its commands start is not on this machine. The status then says `not checked: red-check: ...` with the reason. A skip provides no regression evidence. Wrong settings, a missing project package, a test file that cannot be parsed and a changed case missing from the report are errors, and the run stops. [Add a language](customization.md#add-a-language) describes the settings.

The check judges the test cases that were added and the existing ones that were changed, in every language. The result of another case in the same file neither blocks nor stops the run. A case the check cannot see in the source is not judged: one that a wrapper around `it` makes, one that calls `it` by another name, or a new row in a table that stands outside the test case.

For a supported regression check the driver puts the topic's test files over a temporary copy of the base: those of every QA round with their helpers, as the guard file at the base names them. The developer's work is left out. A test that passes there cannot distinguish the fix, so a fix or planned fix needs at least one case that fails there. Collection errors, import failures and missing results cannot establish the required assertion failure. Check the failure message as well. An assertion can fail for the wrong reason.

## Tests that pass before the change

A rewritten test passes on the base, and so does a new test for behavior the code already has. The red check does not refuse such a case. It puts the case on a list, and a mutant has to show that the test works. This holds for every language the red check runs in.

1. In a fix or planned fix at least one case of the round must be red on the base. Otherwise the round goes back to QA. A Feature goes on when every case is green, because a refactoring looks like that. An error, a skip or a missing result on the base stops the round as before.
2. The code reviewer gets the list. It reads each test and names a one-line change of the implementation that must make it fail. This comes on top of the important mutants it names for every change.
3. After an approval the driver runs each of these mutants on the base commit with the topic's tests. A case that then fails by assertion has passed, and nobody is asked. A crash, an error, a skip or a run over its time limit proves nothing.
4. A case that no mutant turned red is a surviving mutant, also when the reviewer named none for it. The flow judge sends it to QA or the developer, or accepts it.

The [execution report](../ARCHITECTURE.md#inspect-a-run-after-cleanup) shows each case with the change that turned it red, or with the reason it was not proven and the flow judge's answer.

Know the limits:

- A rewritten test that is weaker than the old one is not caught by the driver. The reviewer has to see it in the diff.
- When the flow judge wrongly calls a survivor equivalent or lets it pass, a useless test stays. Its reason is in the report.
- When the flow judge overrules a review that asked for changes, the reviewer's mutants don't run, and neither do those for these cases. The report shows them as not run.
- A hot fix, and a QA round that runs no red check, put no case on the list. A test that QA adds or renames in such a round is not listed either.

## Built programs in the gates' copies

The gates run the tests on a copy made from Git, so an ignored file is not there, a built program included. In a repository that is itself a home, the driver puts your installed build of `coverage-gate` into the copy while tests run: in the coverage gate, the mutation scans and the red check. The tests can run it and cannot write it. `driver.driver_tested_content_programs` names the programs, and `gate_sandbox.protect` holds their places. Any other repository gets nothing.

The gate is an error, and no test runs, in these cases:

- The program is not built on this machine. The message names the command that builds it.
- The topic has a file, a directory or a symlink of its own in that place, or Git does not ignore the place.
- The place is missing in `gate_sandbox.protect`.

A topic that changes the sources of the program is not stopped. Its tests run with your build, which is older than that change, and the gate's result, the status and the execution report name the changed files. Read a passing result accordingly: it says nothing about the changed program. A Python test that needs the changed program fails until the change is installed and built, so merge the source change first.

## Tests that need an environment

A gate runs in a sandbox, so a test that starts a sandbox of its own can show neither red nor green there. Such a test is not exempt. It is checked on both sides in another place, after a person has approved it.

1. The repository names each kind of environment in `.claude/quality-gates.json` under `environments`, read at the base commit. The keys are `marker`, `language`, `profile` (what the sandbox holds, `driver.driver_environment_profiles` in the home configuration), `command`, `timeout_seconds` and `covers` (path patterns of the code these tests are about).
2. QA puts the marker on the test. The red check then judges the other cases only. A skipped test without a declared marker is still an error.
3. The run stops and lists every marked test that the topic adds, takes out, or changes directly or through a file it uses. `wt env approve <topic> -- <reason>` approves the list. A hot fix is asked before its merge.
4. Before the merge the run stops again and names one HEAD. `wt env test <topic>` runs both sides for it: the base with the topic's test files, then the HEAD. The merge check wants a passing record for exactly that HEAD, and the approval of every removal.

| Mode | On the base | On the change | For |
|---|---|---|---|
| `red-green` (default) | every instance fails by assertion | every instance passes | new behavior, a fixed defect |
| `green-green` (written out) | every instance passes | every instance passes | a rewritten test, a test for behavior the base has |

A skip, an error, a missing result or a different set of instances on the two sides fails the run in both modes. Only the person chooses a mode. A mode in the report of QA or in the answer of the flow judge is an error. The approval is for the listed tests, the content of their files, the kind, the modes and the reason. When one of them changes, the run asks again.

These two modes are for marked tests only. `green-green` shows that the tests hold for the old and the new implementation. It does not show that a rewritten test is as strict as the one before it. Compare the two versions with the command in the list before approving.

A topic is refused when it changes a file that decides how tests are run, such as `conftest.py` or `pyproject.toml`, outside the protected test paths. A failed run goes to the flow judge, which can only name the role that repairs it.

Both sides are copies made from Git, so they hold no built program. A profile can name programs that the home builds for its gates under `programs`. The shipped one names `coverage-gate`. In a repository that is itself such a home, the driver mounts your installed build read-only where the code looks for it. The record keeps its hash. Three cases give no record:

- The program is not built on this machine. The message names the command that builds it.
- The base or the topic has something of its own in that place.
- The topic changes the sources of the program. Your build is older than that change, so a run would prove nothing about it. Merge the source change first, update the home, build the program and then run the tests.

The driver cannot see that an installed build is older than the installed sources. Build the programs after each update of the home.

The exit code of the test command counts too. It must be a passing one on the change and on a base where every case must pass, and a failing one on a base where any case must fail. A command that fails although its report shows only passed tests is a failed run.

A marked test must not disappear unnoticed: without its marker it skips itself in every gate, so nothing would run it. When a topic deletes a marked test, takes its marker away, renames it or gives it to another kind, the run stops and lists the removal. `wt env approve <topic> -- <reason>` approves it. The marks and the kinds are those of the base, so taking the kind out of the settings changes nothing. A rename is a removal and a new case. A removal has no mode, because no run can show that losing a test is right: compare the change yourself. When nothing else needs a run, the topic goes on without one. The approval is for the listed tests and the content of the test files, and lapses when these change. The execution report keeps each removal with its reason.

## Why one coverage target is insufficient

For a judged function with cyclomatic complexity C and coverage fraction f, the score is `C² × (1 − f)³ + C`. At 60% coverage, C = 2 scores 2.256 and C = 10 scores 16.4. Both are below the default maximum of 30. At 20% coverage the same C = 10 function scores 61.2 and exceeds that limit. A project can override `limits.crap_max` in its quality configuration. Even at full coverage the score cannot drop below C. If C alone exceeds the allowed score, adding tests alone cannot solve the problem.

The gate also checks unexecuted changed lines and handles missing measurements separately. A low function score cannot excuse every missed change. The split implementation graph returns a CRAP block to QA before paying for mutation and review. If repair needs a design change, surface it.

## Reusing coverage for mutation testing

For Python projects using `select.kind = pytest-contexts`, the driver can collect per-test contexts while it measures coverage. The repository's `coverage` command must be the same as `select.pytest` followed by `--cov={changed_dirs} --cov-branch --cov-report=lcov:{report}`, run from the repository root without custom profile environment variables.

The driver shares the temporary database with both planned and reviewer-selected mutants in the same process, checkout and Git tree. A sandboxed helper reads it. A different tree, a home configuration change, a restart, unreadable data or missing mutant lines brings back the separate baseline. The mutation runner still checks the selected tests on unmodified code before trusting a kill. Rebuild both gates together after updating.

## Check the agreement at two scales

In a Feature, the blind reviewer infers behavior from the change without seeing the plan. The Verifier compares that account with the plan. Agreement can still miss a case both descriptions omit.

An Epic adds a final check across merged Features. Pick one example that crosses a task boundary, such as a value produced by one task and exported by another. Inspect the result against the original requirement before approving the reviewed commit.

## Read the whole report

Mutation plans sample changes on executed lines. A survivor can reveal a missing assertion or a behaviorally equivalent change. Inspect the case before deciding what to repair. Passing the sample says nothing about unsampled changes.

CRAP and mutation judge product code. A changed file that `.claude/guard-paths.json` names under `tests` or `qaConfig` gets no mutant and no CRAP finding, and its exclusion markers are not counted. The guard file is read as committed at the diff base, so a branch cannot exempt its own code. Without a guard file there, every changed file is judged. A guard file that cannot be read or has the wrong shape is an error. Static findings, the linters and the red check still cover test files.

Distinguish an explicit skip from a pass. An unavailable mutation command can produce a documented skip. The implementation graph stops if its coverage suite is skipped. A tool error means the expected evidence could not be produced.
