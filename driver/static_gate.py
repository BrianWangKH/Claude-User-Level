"""The static gate of the driver: the lint-gate binary run as `lint-gate own --repo <cwd> [--facts <file>]`, and its report read,
then the native linters of the languages the change touches.

scanChanges runs the own check alone (its --facts output is what crap_gate reads). scanStatic is the gate the static-gate node
runs: the own check first, then one lint-gate run per native linter that a changed file needs (config driver_static_gate_linters:
`lint-gate <linter> --target <path>...` for ruff and biome, `lint-gate <linter> --manifest <file>` for clippy and golangci-lint,
the manifest being the nearest Cargo.toml or go.mod above each changed file). A language with no changed file runs nothing.
lint-gate runs each native linter in the gate sandbox (lint-gate-core sandbox.rs); the driver gives it a temp directory of its own
and the git directories it may read. When these cannot be made, or the sandbox cannot start, the gate is an error.
`lint-gate ruff` reports only the findings the change brings: it finds the own check's diff base and reads the
base versions of the files with git in the checkout (lint-gate-core ruff.rs), so every native run gets the
driver's git settings, as the own check does (git.programEnv). No caller filters findings itself: the hook and
the static-gate node get the binary's answer.

The binary prints one JSON report on stdout ({gate, status, findings, problems}; a skipped run also has warnings) and exits
0 pass, 1 block, 2 error, or the skip code (3: the native linter is not installed or not configured, so nothing was checked).
A report is held to the contract of every Rust gate (gate_report.contractProblem). The driver accepts it only when its gate is the subcommand that ran. It accepts a pass only when the exit code is 0, the status is pass and there are no findings or problems; a block only
when the exit code is 1, the status is block, there are findings and no problems, and then the findings' messages (as the CLI
gives them, each after its file:line when the message doesn't name the file: findingText) go back to the developer.
A skip is a pass whose message holds the skip warnings: it never passes silently.
Anything else (an unreadable report, a report that disagrees with its exit code, another exit code, a start failure, limits that
cannot be made) is an error, and an error never passes. Every value (binary path, exit codes, linter table) comes from
config/home.json; nothing is hard-coded. A lint-gate run has no time limit: it ends when its process ends, or when the
person stops the run.

The own check judges the whole branch, and clippy and golangci-lint a whole crate or module, whatever the change source lists.
So the QA stage, whose role may change the test files only, splits a block by owner (forOwner): it blocks for the findings in the
owned files, and the findings that are certainly in other files are deferred. A result with deferred findings alone has the status
deferred: no pass, and only the QA stage goes on with it, to the developer. A finding no single owner is known for (no path, a path
outside the checkout or through a symlink, a path that is no file) stays with the stage that found it: it blocks.
"""

import dataclasses
import os
import pathlib
import subprocess
from functools import partial
from typing import NamedTuple

from driver import adapter, change_source, commit_node, config, git, role_guard, role_limits
from driver.gate_report import contractProblem, parseReport, problemText, warningsProblem

PASS = "pass"
BLOCK = "block"
ERROR = "error"
DEFERRED = "deferred"  # no finding in the owned files, but some in others (forOwner)

SUBCOMMAND = "own"
SKIPPED = "skipped"
TARGET_OPTION = "--target"
MANIFEST_OPTION = "--manifest"
GIT_DIR_OPTION = "--git-dir"


class Finding(NamedTuple):
	paths: tuple  # the files of the checkout it can mean, relative to its root; () when it can't be tied to one
	line: int | None
	message: str


@dataclasses.dataclass
class StaticResult:
	"""One run's result. message holds the text of all findings and warnings, so the parts take no part in a comparison."""
	status: str
	message: str
	findings: tuple = dataclasses.field(default=(), compare=False)
	warnings: tuple = dataclasses.field(default=(), compare=False)
	deferred: list = dataclasses.field(default_factory=list)  # the texts of the findings forOwner left to another role


class PlanError(Exception):
	"""The native linters cannot be planned: a changed file has no manifest above it."""


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_lint_gate_binary"))


def reportProblem(report, gate, status):
	"""What breaks the contract of gate's report with this status, "" when it is whole (gate_report.contractProblem). A block
	needs findings, each with a message: the developer gets it after the finding's place (findingText)."""
	if status == BLOCK:
		problem = contractProblem(report, gate, status, empty=("problems",), lists=("findings",))
		if problem or (report["findings"] and all(isinstance(one.get("message"), str) and one["message"] for one in report["findings"])):
			return problem
		return "findings is empty or has one without a message"
	problem = contractProblem(report, gate, status, empty=("findings", "problems"))
	return problem or (warningsProblem(report) if status == SKIPPED else "")


def fileOf(full, cwd):
	"""The absolute path full as a file of the checkout cwd, relative to its root; None when it leaves the checkout, is no
	file, or goes through a symlink (whose file it is can't be told by its name then)."""
	root = os.path.realpath(cwd)
	for top in (os.path.abspath(cwd), root):
		name = os.path.relpath(full, top)
		real = os.path.join(root, name)
		if not name.startswith(os.pardir) and os.path.isfile(real) and os.path.realpath(real) == real:
			return name
	return None


def filesOf(cwd, bases, path):
	"""The files of the checkout cwd that the path of a finding can mean. A relative path is tried from each of the absolute
	directories bases, since a linter reports it from a directory of its own choice."""
	if not isinstance(path, str) or not path:
		return ()
	found = {fileOf(os.path.normpath(os.path.join(base, path)), cwd) for base in bases}
	return tuple(sorted(found - {None}))


def unplaced(path):
	return ()


def judge(name, gate, statusOfCode, done, filesOfPath=unplaced):
	"""The StaticResult of one lint-gate run (Completed) of the subcommand gate, by the rules of the module docstring. name: how
	its errors call it; statusOfCode: the exit codes that are a result, each with the status its report must have; filesOfPath:
	the files the path of a finding can mean (filesOf)."""
	status = statusOfCode.get(done.returncode)
	if status is None:
		return StaticResult(ERROR, f"{name}: exit {done.returncode}: {problemText(done)}")
	report = parseReport(done.stdout)
	problem = reportProblem(report, gate, status)
	if problem:
		detail = f"{problem}: {problemText(done)}" if report is None else problem
		return StaticResult(ERROR, f"{name}: exit {done.returncode}, status {status}: {detail}")
	if status == SKIPPED:
		return StaticResult(PASS, "\n".join(report["warnings"]), warnings=tuple(report["warnings"]))
	findings = tuple(Finding(filesOfPath(one.get("path")), one.get("line"), one["message"]) for one in report["findings"])
	return StaticResult(status, "\n".join(findingText(finding) for finding in findings), findings)


def scanChanges(cwd, binary=None, factsFile=None):
	"""Runs `<binary> own --repo <cwd>` and returns a StaticResult (pass, block or error). With factsFile, the binary also
	writes its facts there (`--facts <file>`), which crap_gate reads."""
	program = binary or binaryPath()
	codes = config.exitCodeMap("driver_lint_gate_exit_codes")
	command = [program, SUBCOMMAND, "--repo", str(cwd)]
	if factsFile is not None:
		command += ["--facts", str(factsFile)]
	try:
		done = adapter.runGateProcess(command, cwd=cwd, env=git.programEnv(cwd))  # the binary runs git on the worktree
	except (git.GitError, OSError, subprocess.SubprocessError) as error:
		return StaticResult(ERROR, f"lint-gate: cannot run {program}: {error}")
	return judge("lint-gate", SUBCOMMAND, {codes["pass"]: PASS, codes["block"]: BLOCK}, done,
		partial(filesOf, cwd, [os.path.abspath(cwd)]))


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


def pathBases(argv, cwd):
	"""The directories a native linter's relative paths may start from: the checkout and, for a run on a manifest, every
	directory from the manifest's up to it (clippy reports from the workspace root, wherever above the crate that is)."""
	bases = [os.path.abspath(cwd)]
	if argv[0] == MANIFEST_OPTION:
		directory = os.path.dirname(argv[1])
		while directory.startswith(bases[0] + os.sep):
			bases.append(directory)
			directory = os.path.dirname(directory)
	return bases


def judgeNative(linter, returncode, stdout, stderr, filesOfPath=unplaced):
	"""The StaticResult of one native linter run: judge, with the skip code as a result too."""
	codes = config.exitCodeMap("driver_lint_gate_exit_codes")
	statusOfCode = {codes["pass"]: PASS, codes["block"]: BLOCK, codes["skip"]: SKIPPED}
	return judge(f"lint-gate {linter}", linter, statusOfCode, adapter.Completed(returncode, stdout, stderr), filesOfPath)


def runProcess(command, cwd, preexec, env):
	"""(returncode, stdout, stderr) of one process, started under the preexec restriction with the given environment."""
	done = adapter.runGateProcess(command, cwd, preexec=preexec, env=env)
	return done.returncode, done.stdout, done.stderr


def runNative(linter, argv, cwd, binary, runner, limits):
	"""One native linter run: `<binary> <linter> <argv>` and a --git-dir per limits.gitDirs, under limits.preexec with limits.env
	and the driver's git settings (git.programEnv: lint-gate runs git on the checkout) added to the environment."""
	command = [binary, linter, *argv, *(word for path in limits.gitDirs for word in (GIT_DIR_OPTION, path))]
	try:
		env = {**os.environ, **limits.env, **git.programEnv(cwd)}
		returncode, stdout, stderr = runner(command, cwd, limits.preexec, env)
	except (git.GitError, OSError, subprocess.SubprocessError) as error:
		return StaticResult(ERROR, f"lint-gate {linter}: cannot run {binary}: {error}")
	return judgeNative(linter, returncode, stdout, stderr, partial(filesOf, cwd, pathBases(argv, cwd)))


def combine(parts):
	"""One result of the parts: error when any part is an error, else block when any is a block, else pass. The messages of
	the parts that have one, in order, are the message."""
	statuses = [part.status for part in parts]
	status = ERROR if ERROR in statuses else BLOCK if BLOCK in statuses else PASS
	return StaticResult(status, "\n".join(part.message for part in parts if part.message),
		tuple(finding for part in parts for finding in part.findings), tuple(text for part in parts for text in part.warnings))


def findingText(finding):
	"""The finding as a role reads it (the developer, QA, or a role that didn't see the run): its message, after its
	place (file, and line when known) when it can be tied to a file and the message doesn't name the file already."""
	if not finding.paths or any(path in finding.message for path in finding.paths):
		return finding.message
	place = " or ".join(finding.paths) + (f":{finding.line}" if isinstance(finding.line, int) else "")
	return f"{place}: {finding.message}"


def isOthers(finding, owned):
	"""Whether the finding is certainly another role's: it can be tied to a file, and every file it can mean is outside owned.
	Without owned paths no owner is known."""
	return bool(owned and finding.paths) and not any(role_guard.matchesAny(path, owned) for path in finding.paths)


def forOwner(result, owned):
	"""result for a role that may change only the files the path patterns owned name (module docstring). Only a block is split."""
	findings = getattr(result, "findings", ())
	others = [one for one in findings if isOthers(one, owned)]
	if result.status != BLOCK or not others:
		return result
	mine = tuple(one for one in findings if one not in others)
	message = "\n".join([*(findingText(one) for one in mine), *result.warnings])
	deferred = [findingText(one) for one in others]
	return StaticResult(BLOCK if mine else DEFERRED, message, mine, result.warnings, deferred)


def forTests(scanner):
	"""scanner(cwd) for the QA stage: its result split for the owner of the test files (commit_node.testPathsOf, which the tests'
	commit reads too). Test paths that can't be read are an error: nobody's findings can be told apart then."""
	def scan(cwd):
		result = scanner(cwd)
		if result.status != BLOCK:
			return result
		try:
			return forOwner(result, commit_node.testPathsOf(cwd, git.git))
		except (git.GitError, OSError, ValueError) as error:
			return StaticResult(ERROR, f"static gate: the test paths can't be read, so no finding has an owner: {error}\n{result.message}")

	return scan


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
	program = binary or binaryPath()
	try:
		with role_limits.lintLimits(cwd, limitsFor) as limits:
			return combine([runNative(linter, argv, cwd, program, runner or runProcess, limits) for linter, argv in runs])
	except Exception as error:  # any failure to make the limits refuses the run: the linters never run unrestricted
		return StaticResult(ERROR, f"static gate: the native linters cannot run under the role limits: {error}")


def scanStatic(cwd, binary=None, factsFile=None, changes=None, runner=None, limitsFor=None):
	"""The static gate: the own check (scanChanges), then each native linter the changed files need (scanNative).

	changes: the changed paths (change_source entries); None reads them from the current change source. runner: the process
	runner (runProcess); limitsFor: cwd -> RoleLimits (production uses lintLimits). Both are None in production; tests inject them.
	The own check takes no range: lint-gate own --repo derives its base from the flow mode and the target record.
	"""
	own = scanChanges(cwd, binary=binary, factsFile=factsFile)
	return combine([own, scanNative(cwd, binary=binary, changes=changes, runner=runner, limitsFor=limitsFor)])
