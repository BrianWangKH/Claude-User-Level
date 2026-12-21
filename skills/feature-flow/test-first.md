# Test-first (logic, wiring)

Logic: state machines, calculations, data validation. Wiring: UI or scenes reacting to events, real components together.

Wiring: every entry point a user runs (a CLI, `python -m <module>`, a script) gets at least one test that runs it in a subprocess exactly as the README or PR description says, from the repo root, on a temporary data directory, and checks the exit code and the output files. Tests that import and call `main()` don't catch a broken command line. Name these cases in the test plan.

## 1. Test plan

1. First check that `plans/<topic>.md` cites a source for every external fact it relies on (data source semantics, units, limits, API behaviour). If one is missing or marked "check first", don't plan around it: read the official docs and quote them in the plan when the answer matches the plan; otherwise, or if the docs don't answer it, ask the user. Then spawn `spec-planner`: "Write `plans/tests/<topic>.md` for `plans/<topic>.md`". Its report names the file and the case count. In revision rounds the planner edits the file itself.
2. Spawn `spec-reviewer` on both files.
3. Revision rounds: edit the test plan yourself only when agents.md "Doing an agent's step yourself" allows it (local findings, `direct ≤ 0.5 × dispatch`); otherwise spawn a **new** `spec-planner` (don't resume the old one: a resumed agent re-reads its whole context on every request and runs out of budget in 2–3 requests). Give it an explicit edit list (case ids and what changes) plus every finding of the spec-reviewer's report **verbatim** (id, rule, text, suggested change), never a summary; the verdict line, praise and restated context may be left out. Then resume the same `spec-reviewer` until it APPROVEs.
4. Ask the user only questions that change what they see or do, in product terms. Decide internal contracts yourself and tell the user what you decided. Pass the answers on.

## 2. Tests

1. Spawn `qa` pointing at the reviewed test plan.
2. Run the tests yourself (project-flow). Verify that new tests fail for the expected missing behavior and existing tests still pass. Send parse errors, incorrect assertions and unintended failures back to `qa`. If the test command cannot start or its configuration fails to load, report the environment problem. The LangGraph driver checks the red phase in its own test-first path.
3. Commit the test files with explicit paths: "Add tests for <feature>".
4. Append the commit hash to `## QA commits` in `plans/<topic>.md`. Later steps always take the hash from there, never from `git log`.

## 3. Implementation

1. Spawn `developer` with the plan paths. Confirm the working tree is clean after the test commit. Fix rounds use a fresh `developer` with the findings verbatim (agents.md, "Fresh agent or resume").
2. If it reports a test as wrong, judge it against the plan: either the test goes back to `qa`, or the developer complies.
   If its report ends with `NEEDS-TEST: <what>` (the quality gate wants coverage only a test can give), send that line verbatim to a fresh `qa`, verify and commit the tests as in section 2, then a fresh `developer` finishes.
3. Verify yourself:
   - Check Git refs and the diff against the role boundaries in `.claude/guard-paths.json`. Stop and report unexpected changes. Include shared-file changes in the review. In a LangGraph run the driver compares role snapshots automatically.
   - Run the suite and the project completion checks listed in project-flow.
   - The commit hook runs static, coverage and CRAP checks. If it refuses the commit, send the reported items to a fresh `developer`. Route missing tests to `qa` first.
4. Commit the implementation with explicit paths: "Implement <feature>".

## 4. Review

1. Spawn `code-reviewer` with the Agent tool, in the background, with a focused prompt covering the implementation diff and the plan's acceptance criteria.

   For an interactive review, use `mutate-request <spec.json>` to check proposed mutants. The spec is a JSON array of `file`, `line`, `find` and `replace` objects for one language. The hook returns the scan result in the command refusal. Check its status and review survivors. In a driver run the graph schedules mutation checks.

   While a reviewer runs, keep tracked and untracked project files unchanged and do not run other agents. Discussion, reading and editing ignored plans are fine. Check the diff when review ends.
2. When it completes, record its agent id under `## Reviewer` in `plans/<topic>.md`. Later rounds take the id from there.
3. Compare its intent bullets with `plans/<topic>.md`: scope creep, missing rules, unintended behaviour changes. Treat any mismatch as a finding.
4. Rules the test plan marks as not automatically testable (in its traceability table): check each against the diff yourself and note the result under `## Reviewer`. A rule not followed is a must-fix finding for the developer. Skip if there are none.
5. Route must-fix findings:
   - test gaps → a fresh `qa` with the findings verbatim. Verify the new tests fail for the right reason, commit them, append the hash to `## QA commits`, **before** the developer round.
   - implementation issues → a fresh `developer` with the findings verbatim.
6. Later rounds of the same review (its own findings fixed): SendMessage to the id under `## Reviewer` ("fixed, please re-review"); it remembers its findings, while a new reviewer gets only the fixed prompt and would review the whole diff again. Don't paraphrase the plan to it. If resuming fails, stop and tell the user; don't start a new reviewer on your own. A new round after the plan gained rules (new code, often hours later) starts at step 1 with a new reviewer; record its id under `## Reviewer`.
7. Repeat until APPROVE. Collect the reviewer's follow-ups for the TODO update. After the last APPROVE only pure documentation (.md, .txt, .rst outside the test paths) may still change: a later commit touching anything else (a test, a config, a script) is refused by the automatic merge until a new round APPROVEs it; so a test added for a reviewer finding or a NEEDS-TEST line that came late costs one more review round before the merge.

## 5. Wrap up

Follow "Wrap up" in `SKILL.md`. Optionally run `/code-review` medium as a last pass before writing the PR description.
