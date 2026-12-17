"""The static gate of the driver: the lint-gate binary run as `lint-gate own --repo <cwd> [--facts <file>]`, and its report read,
then the native linters of the languages the change touches.

scanChanges runs the own check alone (its --facts output is what crap_gate reads). scanStatic is the gate the static-gate node
runs: the own check first, then one lint-gate run per native linter that a changed file needs (config driver_static_gate_linters:
`lint-gate <linter> --target <path>...` for ruff and biome, `lint-gate <linter> --manifest <file>` for clippy and golangci-lint,
the manifest being the nearest Cargo.toml or go.mod above each changed file). A language with no changed file runs nothing.
The native linter processes run under the role's Landlock limits (role_limits.roleLimits, the restriction the role processes
get): when those limits cannot be made, the gate is an error.

The binary prints one JSON report on stdout ({gate, status, findings, problems}; a skipped run also has warnings) and exits
0 pass, 1 block, 2 error, or the skip code (3: the native linter is not installed or not configured, so nothing was checked).
The driver accepts a pass only when the exit code is 0, the status is pass and there are no findings or problems; a block only
when the exit code is 1, the status is block, there are findings and no problems, and then the findings' messages (as the CLI
gives them) go back to the developer. A skip is a pass whose message holds the skip warnings: it never passes silently.
Anything else (an unreadable report, a report that disagrees with its exit code, another exit code, a start failure, limits that
cannot be made) is an error, and an error never passes. Every value (binary path, exit codes, linter table) comes from
config/home.json; nothing is hard-coded. A lint-gate run has no time limit: it ends when its process ends, or when the
person stops the run.
"""

import json
import os
import pathlib
import subprocess
from typing import NamedTuple

from driver import adapter, change_source, config, git, role_limits

PASS = "pass"
BLOCK = "block"
ERROR = "error"

SUBCOMMAND = "own"
SKIPPED = "skipped"
TARGET_OPTION = "--target"
MANIFEST_OPTION = "--manifest"


class StaticResult(NamedTuple):
	status: str
	message: str


class PlanError(Exception):
	"""The native linters cannot be planned: a changed file has no manifest above it."""


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_lint_gate_binary"))


def parseReport(text):
	"""The report as a dict, or None when stdout is not one JSON object."""
	try:
		report = json.loads(text)
	except ValueError:
		return None
	return report if isinstance(report, dict) else None


def findingMessages(findings):
	"""The message of each finding, as the CLI gives it; None when findings is not a list of findings with a message."""
	if not isinstance(findings, list):
		return None
	messages = []
	for finding in findings:
		message = finding.get("message") if isinstance(finding, dict) else None
		if not isinstance(message, str) or not message:
			return None
		messages.append(message)
	return messages


def scanChanges(cwd, binary=None, factsFile=None):
	"""Runs `<binary> own --repo <cwd>` and returns a StaticResult (pass, block or error). With factsFile, the binary also
	writes its facts there (`--facts <file>`), which crap_gate reads."""
	program = binary or binaryPath()
	codes = config.exitCodeMap("driver_lint_gate_exit_codes")
	command = [program, SUBCOMMAND, "--repo", str(cwd)]
	if factsFile is not None:
		command += ["--facts", str(factsFile)]
	try:
		done = adapter.runGateProcess(command, cwd=cwd)
	except (OSError, subprocess.SubprocessError) as error:
		return StaticResult(ERROR, f"lint-gate: cannot run {program}: {error}")
	stderr = done.stderr.strip()
	report = parseReport(done.stdout)
	if report is None:
		detail = stderr or done.stdout.strip()
		return StaticResult(ERROR, f"lint-gate: exit {done.returncode}: unreadable report: {detail}")
	status = report.get("status")
	problems = report.get("problems")
	messages = findingMessages(report.get("findings"))
	noProblems = problems == []
	if done.returncode == codes["pass"] and status == PASS and messages == [] and noProblems:
		return StaticResult(PASS, "")
	if done.returncode == codes["block"] and status == BLOCK and messages and noProblems:
		return StaticResult(BLOCK, "\n".join(messages))
	if isinstance(problems, list) and problems:
		detail = "; ".join(str(problem) for problem in problems)
	else:
		detail = stderr or done.stdout.strip()
	return StaticResult(ERROR, f"lint-gate: exit {done.returncode}, status {status}: {detail}")


def linterTable():
	"""The language table of driver_static_gate_linters (a copy): name -> {extensions, linter, manifest (optional)}."""
	return config.driverValue("driver_static_gate_linters")


def languageOf(path, table):
	"""The language whose extensions name path (lower-case compare), or None."""
	suffix = os.path.splitext(path)[1].lower()
	for name, spec in table.items():
		if suffix in spec["extensions"]:
			return name
	return None


def manifestOf(path, name, root):
	"""The nearest file called name in path's directory or above it, the walk stopping at root.

	Raises PlanError when there is none: a changed file no manifest covers is not checked, so the gate fails closed.
	"""
	root = os.path.abspath(root)
	directory = os.path.dirname(path)
	while True:
		candidate = os.path.join(directory, name)
		if os.path.isfile(candidate):
			return candidate
		if directory == root or os.path.dirname(directory) == directory:
			raise PlanError(f"no {name} above {path}")
		directory = os.path.dirname(directory)


def nativeRuns(cwd, changes, table):
	"""The native linter runs the changes need, as (linter, argv after the linter name), in table order.

	A deleted path, or a path that is not a file, is not checked. A language with no changed file gives no run. Targets are
	absolute paths; clippy and golangci-lint get the one manifest per changed file's nearest manifest, each once.
	"""
	files = {}
	for change in changes:
		if change["status"] == "D":
			continue
		path = os.path.abspath(os.path.join(cwd, change["path"]))
		language = languageOf(change["path"], table)
		if language is None or not os.path.isfile(path):
			continue
		files.setdefault(language, []).append(path)
	runs = []
	for language, spec in table.items():
		if language not in files:
			continue
		if "manifest" in spec:
			manifests = sorted({manifestOf(path, spec["manifest"], cwd) for path in files[language]})
			runs += [(spec["linter"], [MANIFEST_OPTION, manifest]) for manifest in manifests]
		else:
			targets = []
			for path in sorted(files[language]):
				targets += [TARGET_OPTION, path]
			runs.append((spec["linter"], targets))
	return runs


def judgeNative(linter, returncode, stdout, stderr):
	"""The StaticResult of one native linter run, read from its exit code and its JSON report (the rules of the module docstring)."""
	codes = config.exitCodeMap("driver_lint_gate_exit_codes")
	report = parseReport(stdout)
	if report is None:
		detail = stderr.strip() or stdout.strip()
		return StaticResult(ERROR, f"lint-gate {linter}: exit {returncode}: unreadable report: {detail}")
	status = report.get("status")
	problems = report.get("problems")
	messages = findingMessages(report.get("findings"))
	noProblems = problems == []
	if returncode == codes["skip"] and status == SKIPPED and messages == [] and noProblems:
		warnings = report.get("warnings")
		if isinstance(warnings, list) and warnings and all(isinstance(w, str) and w for w in warnings):
			return StaticResult(PASS, "\n".join(warnings))
	elif returncode == codes["pass"] and status == PASS and messages == [] and noProblems:
		return StaticResult(PASS, "")
	elif returncode == codes["block"] and status == BLOCK and messages and noProblems:
		return StaticResult(BLOCK, "\n".join(messages))
	if isinstance(problems, list) and problems:
		detail = "; ".join(str(problem) for problem in problems)
	else:
		detail = stderr.strip() or stdout.strip()
	return StaticResult(ERROR, f"lint-gate {linter}: exit {returncode}, status {status}: {detail}")


def runProcess(command, cwd, preexec, env):
	"""(returncode, stdout, stderr) of one process, started under the preexec restriction with the given environment."""
	done = adapter.runGateProcess(command, cwd, preexec=preexec, env=env)
	return done.returncode, done.stdout, done.stderr


def executorName():
	"""The executor the role limits are made for: the command name of the Claude adapter (driver_claude_command)."""
	return os.path.basename(config.driverValue("driver_claude_command"))


def defaultLimits(cwd):
	"""The role limits of a role run in cwd (role_limits.roleLimits): raises when they cannot be made."""
	return role_limits.roleLimits(cwd, executorName())


def runNative(linter, argv, cwd, binary, runner, limits):
	"""One native linter run: `<binary> <linter> <argv>` under limits.preexec with limits.env added to the environment."""
	command = [binary, linter, *argv]
	env = {**os.environ, **limits.env}
	try:
		returncode, stdout, stderr = runner(command, cwd, limits.preexec, env)
	except (OSError, subprocess.SubprocessError) as error:
		return StaticResult(ERROR, f"lint-gate {linter}: cannot run {binary}: {error}")
	return judgeNative(linter, returncode, stdout, stderr)


def combine(parts):
	"""One result of the parts: error when any part is an error, else block when any is a block, else pass. The messages of
	the parts that have one, in order, are the message."""
	statuses = [part.status for part in parts]
	status = ERROR if ERROR in statuses else BLOCK if BLOCK in statuses else PASS
	return StaticResult(status, "\n".join(part.message for part in parts if part.message))


def scanNative(cwd, binary=None, changes=None, runner=None, limitsFor=None):
	"""The native linters the changed files need, each run under the role limits (the second half of scanStatic, which the
	lint-gate thin hook runs alone). A change that plans no run is a pass; a plan or limits failure is an error."""
	try:
		found = change_source.current().changes(cwd) if changes is None else changes
		runs = nativeRuns(cwd, found, linterTable())
	except (git.GitError, PlanError, OSError) as error:
		return StaticResult(ERROR, f"lint-gate: cannot plan the native linters: {error}")
	if not runs:
		return StaticResult(PASS, "")
	try:
		limits = (limitsFor or defaultLimits)(cwd)
	except Exception as error:  # any failure to make the limits refuses the run: the linters never run unrestricted
		return StaticResult(ERROR, f"static gate: the native linters cannot run under the role limits: {error}")
	program = binary or binaryPath()
	return combine([runNative(linter, argv, cwd, program, runner or runProcess, limits) for linter, argv in runs])


def scanStatic(cwd, binary=None, factsFile=None, changes=None, runner=None, limitsFor=None):
	"""The static gate: the own check (scanChanges), then each native linter the changed files need (scanNative).

	changes: the changed paths (change_source entries); None reads them from the current change source. runner: the process
	runner (runProcess); limitsFor: cwd -> RoleLimits (defaultLimits). Both are None in production; tests inject them.
	The own check takes no range: lint-gate own --repo derives its base from the flow mode and the target record.
	"""
	own = scanChanges(cwd, binary=binary, factsFile=factsFile)
	return combine([own, scanNative(cwd, binary=binary, changes=changes, runner=runner, limitsFor=limitsFor)])
