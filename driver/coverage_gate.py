"""The coverage-gate binary (the Rust CLI) as one gate of the driver: this module only runs it and reads its result.

The measuring is done by the binary: `<binary> --repo <cwd> --language <name> --out <file> --path <files...>` over the
changed files of the uncommitted change. The exit code and the JSON object on stdout decide the gate:
0 pass (measured: the report was written to --out; not measured: the tests passed and the language has no coverage tool,
so there is no report and the reason is on stdout), 1 block (the tests failed; the findings go back to the developer),
3 skipped (the language has no test command at all, or its tool is not on PATH; the reason is on stdout: a normal
outcome, not a failure). Any other exit code, a start failure, a stdout that is not a JSON object, a pass with no report
file, or a skip with no reason is an error: the gate never passes and never skips on an error.
Every value (binary path, exit codes) comes from config/home.json; nothing is hard-coded. The language is
a parameter: this module knows no language. The run has no time limit: it ends when the binary ends, or when the person
stops the run.
"""

import json
import os
import pathlib
import subprocess
from typing import NamedTuple

from driver import change_source, config, coverage_contexts, gate_limits, git
from driver.gate_report import contractProblem, parseReport, problemText

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"
REPORT_GATE = "coverage"  # the gate its report names (coverage-gate-core report.rs)


class CoverageResult(NamedTuple):
	status: str
	message: str
	reportPath: str  # the report file on pass; None otherwise
	seconds: float = None  # wall-clock seconds of the coverage command (the binary's "seconds"); None when absent
	workers: int = None  # the worker count the command ran with (the binary's "workers"); None when absent
	missing: tuple = ()  # the requested paths the coverage report left out (the binary's "missing_in_report"); () when absent
	derivesTargets: bool = None  # the command's targets come from the changed files (the binary's "derives_targets")
	commandHint: str = ""  # the coverage command's hint for a rule 5 message (commandHint, set by scanChanges); "" when none
	measured: bool = None  # the binary's "measured": a coverage report was produced and read; None when the tests did not run
	olderSources: tuple = ()  # changed sources of the home's built programs the tests ran with (given_programs.noted)


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_coverage_gate_binary"))


def reportTiming(report):
	"""(seconds, workers) the binary reported. A key that is absent or null gives None (an older binary, or a run that
	never started the command). A value of the wrong type, or a negative one, raises ValueError."""
	seconds, workers = report.get("seconds"), report.get("workers")
	if seconds is not None and (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0):
		raise ValueError(f"seconds is not a number of seconds: {seconds!r}")
	if workers is not None and (isinstance(workers, bool) or not isinstance(workers, int) or workers < 0):
		raise ValueError(f"workers is not a worker count: {workers!r}")
	return seconds, workers


def coverageFields(report):
	"""(missing, derivesTargets) the binary reported. An absent or null key gives () or None (a skip or an error has none; a
	pass must have both, passProblem). A value of the wrong type raises ValueError."""
	missing, derives = report.get("missing_in_report"), report.get("derives_targets")
	if missing is not None and (not isinstance(missing, list) or not all(isinstance(path, str) for path in missing)):
		raise ValueError(f"missing_in_report is not a list of paths: {missing!r}")
	if derives is not None and not isinstance(derives, bool):
		raise ValueError(f"derives_targets is not a bool: {derives!r}")
	return (tuple(missing) if missing is not None else ()), derives


def measuredFlag(report):
	"""The binary's "measured": true when a coverage report was produced and read, false when the language has no coverage
	(the tests ran alone). An absent or null key means true (a pass must have it, passProblem)."""
	measured = report.get("measured")
	if measured is None:
		return True
	if not isinstance(measured, bool):
		raise ValueError(f"measured is not a bool: {measured!r}")
	return measured


def errorResult(message):
	return CoverageResult(ERROR, message, None)


def blockMessage(report):
	"""The text of a red run: the binary's reason (the failed tests and the file of the whole output, coverage-gate's
	failures) and its findings, when it has any. Both the commit hook and the driver's developer message show it."""
	parts = []
	reason = report.get("reason")
	if isinstance(reason, str) and reason.strip():
		parts.append(reason)
	findings = report["findings"]
	if findings:
		parts.append("coverage-gate findings: " + json.dumps(findings, sort_keys=True))
	return "\n".join(parts) or "coverage-gate: the tests failed (no reason given)"


def runCoverageGate(cwd, language, files, outFile, binary=None, *, fullSuite=False):
	"""Runs the binary over files (paths relative to cwd) and returns a CoverageResult.

	A deletion-only change requests the full suite with no path filters. A pass needs the report file at outFile.
	"""
	if not files and not fullSuite:
		return CoverageResult(SKIPPED, "no changed files", None)
	program = binary or binaryPath()
	command = [program, "--repo", str(cwd), "--language", language, "--out", outFile]
	for path in files:
		command.extend(["--path", path])

	def run(extra):
		done = gate_limits.runGateProcess(command + extra, cwd, env=git.programEnv(cwd))
		return coverageOutcome(done, outFile)

	try:
		return coverage_contexts.measure(cwd, language, outFile, run)
	except (git.GitError, OSError, subprocess.SubprocessError) as error:
		return errorResult(f"coverage-gate: cannot run {program}: {error}")


def passProblem(report):
	"""The keys a pass must have and lacks: what it measured and what it left out. Read as "nothing is missing" they would hide
	a changed file the run did not cover (crap_gate rule 5)."""
	lacking = [key for key in ("measured", "missing_in_report", "derives_targets") if report.get(key) is None]
	return f"a pass without {', '.join(lacking)}" if lacking else ""


def coverageOutcome(done, outFile):
	"""The CoverageResult of one run. A pass, block or skip needs its whole report (gate_report.contractProblem)."""
	codes = config.exitCodeMap("driver_coverage_gate_exit_codes")
	report = parseReport(done.stdout)
	if report is None:
		detail = done.stderr.strip() or "stdout is not a JSON object"
		return errorResult(f"coverage-gate: exit {done.returncode}: {detail}")
	try:
		seconds, workers = reportTiming(report)
		missing, derives = coverageFields(report)
		measured = measuredFlag(report)
	except ValueError as error:
		return errorResult(f"coverage-gate: {error}")
	status = {codes["pass"]: PASS, codes["block"]: BLOCK, codes["skipped"]: SKIPPED}.get(done.returncode)
	if status is not None:
		problem = contractProblem(report, REPORT_GATE, status, empty=("problems",) if status == BLOCK else ("findings", "problems"),
			lists=("findings",) if status == BLOCK else ()) or (passProblem(report) if status == PASS else "")
		if problem:
			return errorResult(f"coverage-gate: exit {done.returncode}: {problem}")
	if done.returncode == codes["pass"]:
		return passingCoverage(report, outFile, measured, seconds, workers, missing, derives)
	if done.returncode == codes["skipped"]:
		reason = report.get("reason")
		if not isinstance(reason, str) or not reason.strip():
			return errorResult("coverage-gate: skipped with no reason")
		return CoverageResult(SKIPPED, reason, None, seconds, workers)
	if done.returncode == codes["block"]:
		return CoverageResult(BLOCK, blockMessage(report), None, seconds, workers, measured=measured)
	return errorResult(f"coverage-gate: exit {done.returncode}: {problemText(done)}")


def passingCoverage(report, outFile, measured, seconds, workers, missing, derives):
	if not measured:
		# the tests passed and the language has no coverage tool: no report, and the reason says so
		reason = report.get("reason")
		if not isinstance(reason, str) or not reason.strip():
			return errorResult("coverage-gate: passed without coverage with no reason")
		return CoverageResult(PASS, reason, None, seconds, workers, missing, derives, measured=False)
	if not os.path.isfile(outFile):
		return errorResult(f"coverage-gate: passed but no report file at {outFile}")
	return CoverageResult(PASS, "", outFile, seconds, workers, missing, derives, measured=True)


def scanChanges(cwd, language, outFile, binary=None):
	"""The gate of the uncommitted change in cwd: the changed paths of git status that still exist, measured by the binary.

	A deleted file (and the old path of a rename) has nothing to measure, so those paths are not passed. The result carries
	commandHint (the coverage command's hint for the rule 5 message) whatever its status. The changed paths come from the
	current change source (change_source.current: the worktree, or the committed range after a merge).
	"""
	root = pathlib.Path(cwd)
	changes = change_source.current().changes(cwd)
	files = sorted({change["path"] for change in changes if (root / change["path"]).exists()})
	result = runCoverageGate(cwd, language, files, outFile, binary, fullSuite=bool(changes) and not files)
	return result._replace(commandHint=commandHint(cwd, language))


def repoEntry(cwd, language):
	"""The repo file's languages.<language> object at cwd (the working tree), {} when the file is missing, not JSON, or
	has no such object: a bad repo file is judged by the coverage gate itself, not here."""
	try:
		with open(os.path.join(cwd, config.driverValue("driver_quality_config_file")), encoding="utf-8") as handle:
			repo = json.load(handle)
	except (OSError, ValueError):
		return {}
	languages = repo.get("languages") if isinstance(repo, dict) else None
	entry = languages.get(language) if isinstance(languages, dict) else None
	return entry if isinstance(entry, dict) else {}


def commandHint(cwd, language):
	"""The hint the old gates end a missing-coverage message with (qg_common.commandHint for the coverage key): the key's
	place, where its value comes from and where to override it. The value is the repo file's languages.<language>.coverage
	when the repo sets it, else the home profile's (toolchains.languages in config/home.json). Not included: the old
	text's "turn it off" note for an automatically detected language, which needs the extension scan of qg_common."""
	key = "coverage"
	repoFile = config.driverValue("driver_quality_config_file")
	if key in repoEntry(cwd, language):
		source = repoFile
	else:
		source = f"the home profile {config.CONFIG_DIR / 'home.json'} section 'toolchains'"
	return f"the command is languages.{language}.{key} (value from {source}); override it in {repoFile}"
