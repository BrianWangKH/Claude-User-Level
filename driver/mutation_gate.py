"""The mutation gate of the driver: the Rust mutation-scan CLI run in two stages, and its result read.

Stage 1 is `mutation-scan plan --repo DIR --facts FILE --coverage FILE --out FILE`: it selects the mutants for the changed
lines the coverage run executed, and writes the plan to --out. The language profiles come from the home, so plan takes no
language. Stage 2 is `mutation-scan run --plan FILE --repo DIR --language NAME --seconds N --workers N`: it runs the plan's
mutants and prints one JSON report on stdout.
The exit codes (from config/home.json driver_mutation_scan_exit_codes): run 0 pass (no survivor), 1 block (survivors are
recorded and routed by the flow judge, never sent straight to the developer), 2 error, 3 skipped (the language has no usable test command, a normal outcome). Plan exits 0 on a
pass and 2 on an error. Any other code, a stdout that is not the CLI's JSON object, a status that does not match the code,
a pass with no plan file, or a skip with no reason is an error: the gate never passes and never skips on an error. A failed
plan stage stops before run.
Every value (binary path, exit codes, texts) comes from config/home.json; nothing is hard-coded here except the
CLI's own subcommand and option names. Neither stage has a time limit in the driver: each runs until it ends or is stopped.
"""

import json
import os
import pathlib
import subprocess
import tempfile
from typing import NamedTuple

from driver import config, gate_limits
from driver.coverage_gate import parseReport
from driver.report_json_schema import mutantSchemaFields

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"


class MutationResult(NamedTuple):
	status: str
	message: str  # the developer text on block, the skip text on skipped, the reason on error; "" on pass
	survivors: tuple = ()  # the CLI's survivor items (file, line, kind, ...) on block; () otherwise
	results: tuple = ()  # every judged mutant the CLI ran (caught and survived, plan order) on pass and block; () otherwise


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_mutation_scan_binary"))


def runProcess(argv, cwd):
	"""The default runner: runs argv in cwd (no time limit) and returns its Completed result. A start failure raises."""
	return gate_limits.runGateProcess(argv, cwd)


def planArgv(program, repo, facts, coverage, out):
	return [program, "plan", "--repo", str(repo), "--facts", str(facts), "--coverage", str(coverage), "--out", str(out)]


def runArgv(program, plan, repo, language, seconds, workers):
	return [program, "run", "--plan", str(plan), "--repo", str(repo), "--language", language, "--seconds", str(seconds),
		"--workers", str(workers)]


def startError(stage, program, error):
	return MutationResult(ERROR, f"mutation-scan {stage}: cannot run {program}: {error}")


def exitError(stage, done):
	"""The error of a stage that exited with a code the gate does not accept: its stderr, else its stdout (where the CLI
	prints its problems)."""
	detail = done.stderr.strip() or done.stdout.strip() or "no output"
	return MutationResult(ERROR, f"mutation-scan {stage}: exit {done.returncode}: {detail}")


def planStage(program, repo, facts, coverage, planFile, runner):
	"""Stage 1: None on a pass (the plan is at planFile), else the error MutationResult."""
	codes = config.exitCodeMap("driver_mutation_scan_exit_codes")
	try:
		done = runner(planArgv(program, repo, facts, coverage, planFile), repo)
	except (OSError, subprocess.SubprocessError) as error:
		return startError("plan", program, error)
	if done.returncode != codes["pass"]:
		return exitError("plan", done)
	report = parseReport(done.stdout)
	if report is None or report.get("status") != PASS:
		return MutationResult(ERROR, f"mutation-scan plan: exit {done.returncode}: stdout is not a pass report")
	if not os.path.isfile(planFile):
		return MutationResult(ERROR, f"mutation-scan plan: passed but no plan file at {planFile}")
	return None


def survivorsOf(report):
	"""The survivor items of a block report, or None when they are not a list of items with file, line and kind."""
	items = report.get("survivors")
	if not isinstance(items, list):
		return None
	for item in items:
		if not isinstance(item, dict) or not isinstance(item.get("file"), str) or not isinstance(item.get("kind"), str):
			return None
		line = item.get("line")
		if isinstance(line, bool) or not isinstance(line, int):
			return None
	return items


def blockMessage(survivors):
	"""The developer text of a block: the heading, then one line per survivor (file, line, kind)."""
	template = config.driverValue("driver_mutation_survivor_text")
	lines = [template.format(file=item["file"], line=item["line"], kind=item["kind"]) for item in survivors]
	return "\n".join([config.driverValue("driver_mutation_block_heading"), *lines])


def resultsOf(report):
	"""The judged mutants of a run report (every result, caught and survived), or None when they are not a list of objects."""
	items = report.get("results", [])
	if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
		return None
	return items


def runVerdict(done, report):
	"""The result of stage 2 from its exit code and its parsed report. A pass and a block carry every judged mutant (results)."""
	codes = config.exitCodeMap("driver_mutation_scan_exit_codes")
	status = report.get("status")
	results = resultsOf(report)
	if results is None and done.returncode in (codes["pass"], codes["block"]):
		return MutationResult(ERROR, "mutation-scan run: results is not a list of mutants")
	if done.returncode == codes["pass"] and status == PASS:
		return MutationResult(PASS, "", (), tuple(results))
	if done.returncode == codes["block"] and status == BLOCK:
		survivors = survivorsOf(report)
		if not survivors:
			return MutationResult(ERROR, "mutation-scan run: block with no readable survivors")
		return MutationResult(BLOCK, blockMessage(survivors), tuple(survivors), tuple(results))
	if done.returncode == codes["skipped"] and status == SKIPPED:
		reason = report.get("reason")
		if not isinstance(reason, str) or not reason.strip():
			return MutationResult(ERROR, "mutation-scan run: skipped with no reason")
		return MutationResult(SKIPPED, config.driverValue("driver_mutation_skip_text").format(reason=reason))
	if done.returncode in (codes["pass"], codes["block"], codes["skipped"]):
		return MutationResult(ERROR, f"mutation-scan run: exit {done.returncode} does not match status {status!r}")
	return exitError("run", done)  # exit 2 (error) and any other code


def runStage(program, repo, planFile, language, seconds, workers, runner):
	"""Stage 2: the result of the run, never a pass on an error. The run's own --seconds budget is the CLI's (see runArgv)."""
	try:
		done = runner(runArgv(program, planFile, repo, language, seconds, workers), repo)
	except (OSError, subprocess.SubprocessError) as error:
		return startError("run", program, error)
	report = parseReport(done.stdout)
	if report is None:
		return exitError("run", done)
	return runVerdict(done, report)


def mutantProblems(cwd, mutants):
	"""The reasons the code reviewer's mutants cannot run in cwd, one text each; [] when every mutant can. A file must be a
	plain repo-relative path, readable; its line must exist and hold the mutant's original text; original and mutated
	must be one line each. Every mutant is checked: an unmatched one is a problem, never dropped."""
	problems = []
	for index, mutant in enumerate(mutants):
		where = f"mutant {index} ({mutant['file']}:{mutant['line']})"
		parts = mutant["file"].split("/")  # not PurePosixPath: it would drop a "." part that the CLI refuses
		if mutant["file"].startswith("/") or any(part in (".", "..") for part in parts):
			problems.append(f"{where}: not a path inside the repo")
			continue
		try:
			with open(os.path.join(cwd, mutant["file"]), encoding="utf-8") as handle:
				text = handle.read()
		except (OSError, ValueError) as error:  # a bad encoding or a NUL byte in the path is a ValueError too
			problems.append(f"{where}: cannot be read ({error})")
			continue
		lines = text.split("\n")
		if text.endswith("\n"):
			lines = lines[:-1]  # the empty piece after the final newline is not a line
		if not 1 <= mutant["line"] <= len(lines):
			problems.append(f"{where}: the file has no such line")
		elif lines[mutant["line"] - 1].rstrip("\r") != mutant["original"]:
			problems.append(f"{where}: the line is not the mutant's original text")
		if any(char in mutant[key] for key in ("original", "mutated") for char in "\r\n"):
			problems.append(f"{where}: original or mutated is more than one line")
	return problems


def planDocument(mutants):
	"""The --plan document `mutation-scan run` reads: its mutants list, each with the fields of the mutant schema file, and
	the counts and notes the plan stage writes (run reads only the mutants)."""
	fields = list(mutantSchemaFields())
	return {
		"mutants": [{field: mutant[field] for field in fields} for mutant in mutants],
		"counts": {"lines": len({(m["file"], m["line"]) for m in mutants}), "candidates": len(mutants),
			"selected": len(mutants)},
		"notes": [],
	}


def writePlan(path, mutants):
	with open(path, "w", encoding="utf-8") as handle:
		json.dump(planDocument(mutants), handle, sort_keys=True)
		handle.write("\n")


def scanMutants(cwd, language, mutants, seconds, workers, binary=None, runner=None):
	"""The gate of the code reviewer's mutants: the mutants are checked against cwd (mutantProblems; any problem is an
	error and nothing runs), written to a plan file in a temporary directory outside the worktree, then run (stage 2 of
	scanChanges). seconds and workers are the coverage run's timing. Returns a MutationResult."""
	program = binary or binaryPath()
	runner = runner or runProcess
	problems = mutantProblems(cwd, mutants)
	if problems:
		return MutationResult(ERROR, config.driverValue("driver_mutants_refused_text").format(problems="; ".join(problems)))
	planName = config.driverValue("driver_mutation_plan_file_name")
	with tempfile.TemporaryDirectory() as scratch:
		planFile = os.path.join(scratch, planName)
		writePlan(planFile, mutants)
		return runStage(program, cwd, planFile, language, seconds, workers, runner)


def scanChanges(cwd, language, factsFile, coverageFile, seconds, workers, binary=None, runner=None):
	"""The gate of the changed code in cwd: the plan from the static facts and the coverage report, then the run of its
	mutants. seconds and workers are the coverage run's timing (the state's coverage_seconds and coverage_workers). The
	plan file lives in a temporary directory that is removed when the gate returns. Returns a MutationResult."""
	program = binary or binaryPath()
	runner = runner or runProcess
	planName = config.driverValue("driver_mutation_plan_file_name")
	with tempfile.TemporaryDirectory() as scratch:
		planFile = os.path.join(scratch, planName)
		failed = planStage(program, cwd, factsFile, coverageFile, planFile, runner)
		if failed is not None:
			return failed
		return runStage(program, cwd, planFile, language, seconds, workers, runner)


def survivorKeyOf(item):
	"""The key of a survivor (file:line:kind), the key the flow judge's equivalent lines use (flow_judge_node.equivalentsOf)."""
	return f"{item['file']}:{item['line']}:{item['kind']}"


def skipJudged(update, equivalents):
	"""A mutation or review-mutant gate's update with the survivors the flow judge judged indistinguishable left out. equivalents:
	the state's equivalent_mutants (recorded with their reason, so a later round skips the same mutant). A block whose survivors
	are all left out is a pass; the gate's own keys (gate, mutation_survivors, review_mutation) keep their shape."""
	if not equivalents:
		return update
	judged = {item["key"] for item in equivalents}
	if "review_mutation" in update:
		result = dict(update["review_mutation"])
		update["review_mutation"] = _skipped(result, judged)
	if "mutation_survivors" in update:
		gate = dict(update.get("gate") or {})
		found = update["mutation_survivors"] or []
		kept = [item for item in found if survivorKeyOf(item) not in judged]
		update["mutation_survivors"] = kept
		status = gate.get("status")
		if status == BLOCK and found and not kept:
			status = PASS
		update["gate"] = {**gate, "status": status, "passed": status in (PASS, SKIPPED),
			"message": "" if status == PASS else gate.get("message", "")}
	return update


def _skipped(result, judged):
	"""A review-mutant result (status, message, survivors) without the judged survivors; a block with none left passes."""
	kept = [item for item in result.get("survivors") or [] if survivorKeyOf(item) not in judged]
	status = result.get("status")
	if status == BLOCK and result.get("survivors") and not kept:
		status = PASS
	return {**result, "status": status, "survivors": kept, "message": "" if status == PASS else result.get("message", "")}


def skippingJudged(node):
	"""A mutation or review-mutant gate node (state in, update out) that skips the survivors judged equivalent (skipJudged)."""
	def run(state):
		return skipJudged(dict(node(state)), state.get("equivalent_mutants"))

	return run
