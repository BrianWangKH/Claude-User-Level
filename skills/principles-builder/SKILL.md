---
name: principles-builder
description: Shared engineering practices for implementation and tests.
user-invocable: false
---

# Building and testing

Trace the failure to a violated contract. Check the assumption behind repeated failures before changing more code. Fix the cause within scope and inspect related paths in the change. Keep unrelated findings separate.

Use the project's formatter and linter on changed files. Run focused tests during iteration. Check both allowed and denied outcomes for guards, including relevant malformed inputs, interruptions and races. Keep failures visible. Report what ran, the observed result and any remaining gap. Leave automated gates to the driver.

For test selection, `~/.claude/scripts/bin/related-tests` suggests files by name. Missing matches do not establish coverage. When assigned a full run, use `python3 ~/.claude/scripts/suite-log.py run <new-log> -- <suite-command>` with skip reasons (pytest `-rs`). Share the log for `python3 ~/.claude/scripts/suite-log.py check <log>` in the same checkout. Avoid repeating the full suite for diagnosis.
