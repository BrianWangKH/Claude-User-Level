"""PreToolUse(Bash), skill-triggered: the native linters (ruff, pyright, biome, tsc, clippy, golangci-lint) over the changes.

The Bash command `python3 ~/.claude/hooks/gates/lint_gate.py` (no arguments) runs the lint-gate binary once per linter the
changed files need (driver/static_gate.scanNative: the linter table and the limits are the driver's) and refuses the call with
the result as the reason (`lint-gate: STATUS: ...`). A linter that is not installed is a skip with its warning; an error
never passes. The own check (complexity, copied blocks) is the static gate's, not this one's.

Reads: the hook input; the change source; the lint-gate binary (outside the sandbox).
Writes: nothing.
Output: check(data) returns the refusal (the result), or None for any other command.
Fails: closed — an exception of this step denies the call (hook-entry's pre entry).
Kind: rule — one driver gate run from a skill's command
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import gate_hook  # noqa: E402
import hookonly  # noqa: E402
from driver import static_gate  # noqa: E402

GATE = "lint-gate"
SCRIPT = "lint_gate.py"


def check(data):
	args = gate_hook.triggerArgs(data, gate_hook.scriptPrefix(SCRIPT))
	if args is None:
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, "not inside a git checkout")
	if args:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, f"takes no arguments, got: {' '.join(args)}")
	result = static_gate.scanNative(root)
	return gate_hook.explicitAnswer(GATE, result.status, result.message)
