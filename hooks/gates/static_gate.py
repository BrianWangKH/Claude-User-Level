"""PreToolUse(Bash) [every session]: the commit gate's first step, the static check (lint-gate own: complexity and copied blocks).

For a `git commit` command the static gate runs the lint-gate binary's own check over the changes and writes its facts file
to .hook-only/gates/ (lint-gate own --facts), which the crap-gate step of the same commit reads. A block or an error refuses
the commit (the later steps do not run); a pass goes on.

Reads: the hook input; the lint-gate binary (outside the sandbox).
Writes: .hook-only/gates/facts.json (the facts file the CRAP command reads).
Output: check(data) returns the refusal, the skip warnings, or None.
Fails: closed — an exception of this step denies the commit (hook-entry's pre entry).
Kind: rule — one driver gate run on every commit
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import gate_hook  # noqa: E402
import hookonly  # noqa: E402
from driver import static_gate  # noqa: E402

GATE = "static-gate"
FACTS_NAME = gate_hook.FACTS_NAME


def check(data):
	if not gate_hook.isCommit(data):
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return None
	facts = os.path.join(gate_hook.workDir(root), FACTS_NAME)
	result = static_gate.scanChanges(root, factsFile=facts)
	return gate_hook.commitAnswer(GATE, result.status, result.message)
