"""PreToolUse(Bash) [every session]: the commit gate's second step, the coverage run (the tests of the changed files).

For a `git commit` command the coverage gate runs the coverage-gate binary once per language of the changed files
(driver/coverage_gate.runCoverageGate: the tests run, and the report is written to --out). The reports of the languages are
merged into .hook-only/gates/coverage.json, and the run's state (its status, the paths the report left out, whether those
targets came from the diff, the coverage command's hint) into coverage-state.json, which the CRAP step of the same commit
reads. A failing test, a block or an error refuses the commit; a pass goes on (a language with no coverage tool is a pass
with its reason shown).

A result of an identical state is reused (hooks/lib/gate_reuse.py): a pass for the same fingerprint of the tree, a red run
only within failed_result_reuse_seconds; anything unsure runs the binary again.

Reads: the hook input; the change source; the coverage-gate binary (outside the sandbox); the reuse records.
Writes: .hook-only/gates/coverage.json and coverage-state.json, and the reuse records (result-/failed-<fingerprint>.json).
Output: check(data) returns the refusal, the warnings, or None.
Fails: closed — an exception of this step denies the commit (hook-entry's pre entry).
Kind: rule — one driver gate run on every commit
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import homeconfig  # noqa: E402
import clock  # noqa: E402
import gate_hook  # noqa: E402
import gate_reuse  # noqa: E402
import hookonly  # noqa: E402
from driver import change_source, config, coverage_gate, git, static_gate  # noqa: E402

GATE = "coverage-gate"
REPORT_NAME = gate_hook.REPORT_NAME
STATE_NAME = gate_hook.STATE_FILE_NAME
PASS = gate_hook.PASS
BLOCK = gate_hook.BLOCK
ERROR = gate_hook.ERROR
SKIPPED = gate_hook.SKIPPED


def languageFiles(root):
	"""{language: [changed path]} for the changed files that exist and have a language (static_gate's linter table)."""
	table = static_gate.linterTable()
	found = {}
	for change in change_source.current().changes(root):
		path = change["path"]
		if change["status"] == "D" or not os.path.exists(os.path.join(root, path)):
			continue
		language = static_gate.languageOf(path, table)
		if language is not None:
			found.setdefault(language, set()).add(path)
	return {language: sorted(paths) for language, paths in found.items()}


def combined(statuses):
	"""One status of the languages' statuses: error beats block, block beats pass, pass beats skipped."""
	for status in (ERROR, BLOCK, PASS):
		if status in statuses:
			return status
	return SKIPPED


def evaluated(root, work):
	"""One run of the coverage gate per language: {status, message, state, report} (report: the merged coverage report,
	empty when nothing was measured). Each language's own report is written to work."""
	statuses, messages, merged, missing, hints = [], [], {}, [], []
	derives = False
	for language, files in languageFiles(root).items():
		result = coverage_gate.runCoverageGate(root, language, files, os.path.join(work, f"coverage-{language}.json"))
		statuses.append(result.status)
		if result.message:
			messages.append(result.message)
		if result.status == PASS and result.reportPath:
			merged.update(gate_hook.readJson(result.reportPath))
		missing += list(result.missing)
		derives = derives or result.derivesTargets is True
		hints.append(coverage_gate.commandHint(root, language))
	status = combined(statuses) if statuses else PASS
	state = {"schema": gate_hook.SCHEMA, "status": status, "missing": sorted(set(missing)), "derivesTargets": derives,
		"commandHint": "; ".join(dict.fromkeys(hints))}
	return {"status": status, "message": "\n".join(messages), "state": state, "report": merged}


def fingerprintOf(root):
	"""The fingerprint of the state under check (gate_reuse.fingerprint), against the branch's base commit; None when the
	base or the state cannot be read, so the gate runs again."""
	try:
		base = git.baseCommit(root)
	except (git.GitError, OSError):
		return None
	return gate_reuse.fingerprint(root, base, homeconfig.path(homeconfig.HOME), homeconfig.path(homeconfig.LOCAL))


def measure(root, work):
	"""Returns (status, message, state): the result of an identical state when one is recorded and may be reused
	(gate_reuse), else the gate's run per language. The merged report and the state are written to work for the CRAP step."""
	now = clock.now().timestamp()
	fp = fingerprintOf(root)
	result = gate_reuse.reusable(work, fp, now, config.qualityValue("failed_result_reuse_seconds")) if fp else None
	if result is None:
		result = evaluated(root, work)
		if fp:
			gate_reuse.store(work, fp, result, now)
	if result["status"] in (PASS, SKIPPED):  # the CRAP step reads the merged report: an empty one when nothing was measured
		gate_hook.writeJson(os.path.join(work, REPORT_NAME), {**result["report"], "schema": gate_hook.SCHEMA})
	gate_hook.writeJson(os.path.join(work, STATE_NAME), result["state"])
	return result["status"], result["message"], result["state"]


def check(data):
	if not gate_hook.isCommit(data):
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return None
	status, message, _ = measure(root, gate_hook.workDir(root))
	return gate_hook.commitAnswer(GATE, status, message)
