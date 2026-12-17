"""PreToolUse(Bash), skill-triggered: the security gate over the changes (gitleaks, semgrep, osv, cargo-audit, guarddog).

The Bash command `python3 ~/.claude/hooks/gates/security_gate.py` (no arguments) runs the gate and refuses the call with its
result as the reason (`security-gate: STATUS: pass|block|error` and the findings or problems). The changes come from the
change source (driver/change_source), so a worktree scans its uncommitted change and a merge its committed range.
The scan is the security-gate binary's, run by driver/security_gate.py; this module only triggers it and returns the result.

Reads: the hook input; the change source; the security-gate binary (outside the sandbox).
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
from driver import security_gate  # noqa: E402

GATE = "security-gate"
SCRIPT = "security_gate.py"


def check(data):
	args = gate_hook.triggerArgs(data, gate_hook.scriptPrefix(SCRIPT))
	if args is None:
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, "not inside a git checkout")
	if args:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, f"takes no arguments, got: {' '.join(args)}")
	result = security_gate.scanChanges(root)
	return gate_hook.explicitAnswer(GATE, result.status, result.message)
