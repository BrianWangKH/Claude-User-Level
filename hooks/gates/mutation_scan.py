"""PreToolUse(Bash), skill-triggered: the reviewer's own mutants, run by the mutation-scan binary.

The Bash command `mutate-request <spec.json>` (the code reviewer's request) reads a JSON list of mutants, each {"file", "line",
"find", "replace"} (the mutant schema in driver/mutant-schema.json and driver/mutation_gate.mutantProblems), and refuses the
call with the result as the reason (`mutation-scan: STATUS: ...` and the survivors). All the mutants must be in one language.
The coverage run of their files (driver/coverage_gate) gives the timing the mutants' time limits are set from; the mutant
run is driver/mutation_gate.scanMutants. A spec that is not a list, names no file, or spans languages is an error.

Reads: the hook input; the spec file (relative to the checkout); the coverage-gate and mutation-scan binaries (outside the
sandbox).
Writes: .hook-only/gates/mutation-coverage.json (the coverage run's report, for this request only).
Output: check(data) returns the refusal (the result), or None for any other command.
Fails: closed — an exception of this step denies the call (hook-entry's pre entry).
Kind: rule — the reviewer's mutants, run from a skill's command
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import gate_hook  # noqa: E402
import hookonly  # noqa: E402
from driver import coverage_gate, mutation_gate, static_gate  # noqa: E402

GATE = "mutation-scan"
TRIGGER = "mutate-request"
COVERAGE_NAME = "mutation-coverage.json"


def languageOf(mutants):
	"""The one language of the mutants' files, or an error text."""
	table = static_gate.linterTable()
	names = {static_gate.languageOf(mutant["file"], table) for mutant in mutants}
	if None in names:
		return None, "a mutant names a file with no language in the linter table"
	if len(names) != 1:
		return None, "the mutants span several languages: " + ", ".join(sorted(names))
	return names.pop(), ""


def readMutants(root, path):
	"""(mutants, error text): the spec file's JSON list of mutants, each a dict with a file name."""
	try:
		mutants = gate_hook.readJson(os.path.join(root, path))
	except (OSError, ValueError) as error:
		return None, f"cannot read the spec {path}: {error}"
	if not isinstance(mutants, list) or not mutants:
		return None, f"the spec {path} is not a non-empty JSON list of mutants"
	if not all(isinstance(mutant, dict) and isinstance(mutant.get("file"), str) for mutant in mutants):
		return None, f"every mutant in {path} needs a file name"
	return mutants, ""


def check(data):
	args = gate_hook.triggerArgs(data, TRIGGER)
	if args is None:
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, "not inside a git checkout")
	if len(args) != 1:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, "mutate-request takes one spec file")
	mutants, problem = readMutants(root, args[0])
	if mutants is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, problem)
	language, problem = languageOf(mutants)
	if language is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, problem)
	files = sorted({mutant["file"] for mutant in mutants})
	cover = coverage_gate.runCoverageGate(root, language, files, os.path.join(gate_hook.workDir(root), COVERAGE_NAME))
	if cover.status != gate_hook.PASS:
		return gate_hook.explicitAnswer(GATE, cover.status, cover.message)
	if cover.seconds is None or cover.workers is None:
		return gate_hook.explicitAnswer(GATE, gate_hook.ERROR, "the coverage run gave no timing for the mutants")
	result = mutation_gate.scanMutants(root, language, mutants, cover.seconds, cover.workers)
	return gate_hook.explicitAnswer(GATE, result.status, result.message)
