---
name: refactor
description: How to change the structure of working code without losing behaviour - lock today's behaviour with characterization tests first, compare old and new over generated inputs, keep a removed-behaviour table for the commit message, record (not fix) the bugs found on the way, small steps with tests after each. For the home and for repos. No agent preloads it; a developer loads it on demand (Skill tool) when a task is a refactor.
---

# Refactor

A refactor changes how code is organised, never what it does for its callers. Every step below exists to prove that, or to name each deliberate exception. The industry names for the techniques: characterization tests (Michael Feathers, *Working Effectively with Legacy Code*) and the refactoring catalogue (Martin Fowler, *Refactoring*). Use the names; this file holds the rules.

The project's own rules win where they are stricter (its `CLAUDE.md`, the plan, the home's `hooks/RULES.md` for home code).

## 1. Lock today's behaviour first

Before changing a line, make sure a test fails when the behaviour you are about to move changes.

- List the behaviours the code you will touch has: each output, each side effect (files, state, events, exit codes, messages a person or program reads), each error path.
- For each, find the test that fails when it changes. None: write a characterization test against the **current** code and see it pass there, before the change. It asserts what the code does today, right or wrong; a wrong behaviour you find goes to section 5, not into the test as the "fixed" value.
- Output other programs parse (command lines, JSON, report lines): compare the expected bytes or schema for fixed inputs. For example, the worktree CLI tests exercise the pane and queue outputs with deterministic driver responses.
- Collect the suite's test IDs before the change, one list per suite, and compare them after the last step: every removed ID needs a row of the removed-behaviour table (section 3), every added ID a test the plan names. The commands are in the project's own skill.
- Prove each new locking test bites: break the behaviour by hand (one mutation), see the test fail, put it back, see it pass. A test that never failed proves nothing.

## 2. Old vs new over generated inputs

When the change replaces a decision (which mode, which branch, which registration, which rows), compare the old rule and the new one over every combination of inputs, not a few examples.

- During a live migration, an old rule may be recorded as test data to explain the change. Once that migration is complete, move the obsolete baseline and its old-flow-only tests to the repository's `legacy/` directory; they are not part of the installed home or normal suite.
- Check the transcription against the real old code first, on a sample of the matrix, before trusting it as the baseline.
- Build the matrix from every input dimension and its edge values (absent, empty, garbage, each valid value, conflicting sources) and run old and new on every cell. For decisions with multiple callers and configuration sources, include each combination.
- Classify every cell: same answer, or a change with a named reason. A change no reason explains fails the test. Print the counts per reason so the report can quote them.
- A registration or table that replaces an older one: keep the old one as a snapshot and assert every old entry is replaced or listed as removed with a reason, and every replacement names a real old entry. Example: `hooks/tests/old-registrations.json` with `test_every_old_registration_is_replaced_or_listed_as_removed` in `hooks/tests/test_hook_entries.py` (these test files are not included in the public version).
- Reading code incrementally instead of whole: include every boundary in the cut points (mid-line, after a newline, a last line without a newline).
- Equivalence proves the migration, not that each behaviour is protected; section 1 does that.

## 3. Removed-behaviour table

Every behaviour the change removes or changes gets a row; the table goes into the commit message.

| Behaviour | Why removed or changed | Who owns it now | Locking test |
|---|---|---|---|
| what the old code did, one behaviour per row | the reason | `path:function`, or `dropped on purpose` | the test that fails if the new owner stops doing it; for a dropped one, the test that shows it is gone, or `none` with why |

- Start from the skeleton: `python3 ~/.claude/scripts/removed-table.py` prints one row per stretch of lines the branch removes or replaces against its base (path, line, first removed line; the other cells empty) and the removed-line count per file, so no removed stretch is forgotten. It only says where to look: what the lines did, the reason, the owner and the test are yours to write, and a behaviour that changed without a removed line (an added condition, a value changed elsewhere) has no row until you add one.
- Rules, docs and markdown count: a rule removed from a skill or playbook is a behaviour of the flow.
- A row without an owner and without a reason is a blocker: the reviewer sends the change back.
- The old files themselves stay in version control history; no archive copies.

## 4. Small steps

- One move per step (extract, rename, inline, move a file, swap one caller to the new function); run the narrowest tests after each, the full suite at the end.
- At the end, collect the test IDs again and compare them with the list taken in section 1 (project skill for the commands): an ID that is gone or new and not accounted for is a finding.
- Keep the old and new side by side while callers move over, then remove the old one in its own step with its row in the table.
- After a move or rename, update every reference (code, docs, tests); a path checker such as a link or reference checker catches the ones you missed.
- Never change a check's threshold, a snapshot or a value to make a number pass; a check that fails tells you what the change broke.

## 5. Bugs found on the way

Record, don't fix: file and line, what happens, which direction it errs (fails open, wrong number, data loss) and how you saw it. Fix it only when the change already rewrites that code; then it gets its own row in the table and its own test. A bug in the dangerous direction (a guard that lets through, lost data) is reported at the top of your report.

## 6. Report

- the removed-behaviour table
- the locking tests you added, each with its mutation check (broken: failed, restored: passed)
- the old-vs-new counts per reason
- bugs found, recorded not fixed
