---
name: agent-common
description: Rules every flow subagent follows - budget and checkpoints, asking for help early, test scope, tools, and the report format. Preloaded by qa-planner, spec-reviewer, qa, developer and code-reviewer.
user-invocable: false
---

# Rules for every flow agent

## Budget and asking for help

- Your dispatch message has a `Budget: <T> min, $<U>` line. Run `date` when you start and check it at natural breaks: you can see the minutes, not the USD.
- The budget is the expected size of your work, not a limit: aim to finish within it. At its minutes, finish if what remains is small; if the rest clearly won't fit (now or earlier), stop at a clean point and report `CHECKPOINT`: what is done, what you tried, your current hypothesis, what remains, what finishing would cost.
- Report `BLOCKED` early, without waiting for the budget, if after 2 failed fixes on the same premise that premise can't be verified or proves wrong (skill `principles`), the problem is outside this assignment, the spec is unclear, or the environment blocks you (sandbox, permission, hang).
- A hook counts both minutes and USD and denies your tool calls a little past the budget (`budget_headroom_factor` × it): a tool call denied with a budget message means stop now and report as the message says. Don't retry the tool or work around it.
- A tool call refused by a hook, the permission classifier or the sandbox: never retry it, nor the same kind of operation reworded, split or done another way. Every refused attempt counts, can pause auto mode and can block later calls that would have been allowed. Report it (`BLOCKED` when the rest needs it) with the call and the refusal word for word; only the person, through the permission system, can allow it.

## Repo

- Never commit, push, stash, or create or switch branches; never rewrite history. A hook compares the repo when you start and stop and reports any change outside your role to the user, however it was made.
- Never edit the project's TODO; suggest changes in your report instead.

## Tests

- While iterating, run the narrowest scope (one test or one file) with a timeout; run the full suite only to confirm.
- To pick that scope after a change: `~/.claude/scripts/bin/related-tests` (a built Rust binary, not a script; the build is in `hooks/tools/build-gates.py`) prints the test files whose text names a file the branch changed, one per line, for the project's test command (`--relative-to <dir>` when that command runs from a subdirectory; test files outside it are listed apart, to run with their own command). Its `no test names` list on stderr is its limit: those changed files (Markdown, config values, code only run through a subprocess) are covered only by the full run. An exit code other than 0 means it found nothing to run, never that nothing needs running.
- Run the full suite with `run_in_background` and wait for its completion notification; give it no timeout of your own (a suite only grows, so any fixed one runs out).
- When a full run is asked for, take it through the log: `python3 ~/.claude/scripts/suite-log.py run <new log file> -- <the project's full test command>` (same output and exit code, plus a header naming the commit and the content tested), and give the log's path in your report. A pytest command needs `-rs` (or `-ra`): without it the skips aren't listed, and the check fails as soon as one test is skipped. Whoever reviews then runs `python3 ~/.claude/scripts/suite-log.py check <log>` from inside the checkout the log is about, instead of the suite: it fails when the tree changed since the run, the run didn't pass, or a skip is hidden or has no reason.
- Never run the full suite repeatedly to bisect, probe or mutate (the code reviewer's fixed mutations are the only exception).
- A test that hangs or flakes and isn't yours to fix: at most 3 narrow runs, then report it as `BLOCKED` (test name, symptom, what you tried).

## Tools

- Reading, searching and Bash: the global `CLAUDE.md` "Tools". qa-planner and spec-reviewer use Bash only to search (`grep`, `rg`, `find`, `git log`/`git show`), never to write files or run tests. To search the repo's own files, prefer `git grep` (tracked files only): a recursive `grep -r` also walks sandbox placeholders for protected paths (`.mcp.json`, `.claude/loop.md`, …) and fills the output with `Permission denied`.
- To wait for a background process, use the tool's own background notification (`run_in_background`) or wait on a file it writes (`until [ -e <file> ]; do sleep 5; done`). A PID is only valid inside the same Bash command (`cmd & pid=$!; wait $pid`): each sandboxed Bash command runs in its own pid namespace, so `wait <pid>` or `kill -0 <pid>` in a later command always fails. Never wait with `pgrep -f <pattern>`: the waiting loop's own command line contains the pattern, so it matches itself and never ends. Every wait gets a timeout.

## Before you hand back

If you wrote or changed code files (qa: tests and fixtures; developer: implementation), run the project's formatter and linter (`project-flow` names the commands) on exactly those paths and fix what they report. Don't run them on the whole repo: a whole-repo format also rewrites files outside your role, and sandbox placeholders make a whole-repo scan fail.

## Report

Start with the **header**: one `FIELD: value` per line, before anything else, nothing else on those lines. The hooks read only the header, and a hook denies a hand-back whose header is missing or wrong (it says what to fix; hand back again with the header first):

| Role | Header lines |
|---|---|
| every role | `STATUS: DONE`, `STATUS: CHECKPOINT` or `STATUS: BLOCKED` (first line) |
| qa-planner (DONE) | `QUESTIONS: Q1 Q2` (open questions for the user) or `QUESTIONS: none` |
| spec-reviewer (DONE) | `VERDICT: APPROVE` or `VERDICT: CHANGES REQUESTED`; `QUESTIONS: ...` as above |
| code-reviewer (DONE) | `VERDICT: ...`; with CHANGES REQUESTED, `FIX-QA: F1 F3` and `FIX-DEVELOPER: F2` (must-fix finding ids per route, `none` if none); always `FOLLOW-UP: F4` (follow-up ids) and `NEEDS-DECISION: F5` (ids that need a decision), `none` if none; no id on two routes |
| developer | `NEEDS-TEST: <what to test>`, only when a test is needed |

Then the `CHECKLIST` blocks of the principles skills you ran (the hooks don't read them), then your role's report, in the **Full** style of the global `CLAUDE.md` "Output": fragments are fine, one fact per line, no preamble, no recap of the assignment, no praise; code, paths, commands, error messages, test names and numbers stay verbatim. Keep it short: the orchestrator re-reads every report on each later request. Long material goes into the files you were asked to write, not into the report. developer and qa: at most about 1,500 characters (status, pass/fail counts, files changed, open problems). Reviewers: the orchestrator passes your findings on verbatim, so write each finding once and tersely (id, file:line, rule, problem, suggested change), without restating context or praise. End with:

- **Effort:** tool calls (approx.), test runs, minutes from your start `date`.
- **Friction:** anything that wasted time or tokens (unclear instructions, missing notes, blocked commands, retries), one line each. "None" if none.
