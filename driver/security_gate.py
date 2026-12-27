"""The security-gate binary (the Rust CLI) as one gate of the driver: this module only runs it and reads its result.

The scanning is done by the binary. For each configured subcommand it runs `<binary> <subcommand> --path <file> ...` over
the changed files of the uncommitted change, and reads the exit code (pass, block, error) and the JSON report on stdout.
Every value (binary path, subcommands, exit codes) comes from config/home.json; nothing is hard-coded. A run has no time
limit: it ends when the binary ends, or when the person stops the run (the group is killed).
A binary that cannot start, an unknown exit code or an unreadable report is an error: the gate never passes.
A subcommand whose engine, rules or database is not installed exits with the skip code (driver_security_gate_exit_codes
skipped): that is not a block, and it is not an error. The gate passes with the skip warnings in its message, one per item
the scan did not check, so the result never reads as scanned clean.
Every result needs its whole report (reportProblem): it names the subcommand that ran as its gate (security-gate-core
gates/*.rs GATE), has the status of its exit code, and findings and problems are both there as lists, empty unless a block
lists its findings. Anything else is an error that names the fault.
"""

import json
import pathlib
import stat
import subprocess
from typing import NamedTuple

from driver import adapter, change_source, config, git
from driver.gate_report import contractProblem, parseReport, problemText, warningsProblem

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"


class SecurityResult(NamedTuple):
	status: str
	message: str


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_security_gate_binary"))


def inputArgs(cwd, files, rangeText):
	"""The input form of every subcommand: --repo and --range over the committed range (the binary reads the commits, merges
	included), else one --path per file of the uncommitted change (the binary takes one value per option)."""
	if rangeText is not None:
		return ["--repo", str(cwd), "--range", rangeText]
	return [item for path in files for item in ("--path", optionSafe(path))]


def optionSafe(path):
	"""path in the form the binary takes: it refuses a value that starts with a dash, which would read as an option."""
	return f"./{path}" if path.startswith("-") else path


def reportProblem(report, subcommand, status):
	"""What breaks the contract of this subcommand's report with this status, "" when it is whole. Its notes (what a run saw
	and did not count) are no part of the contract; a skip names each item it did not scan in its warnings."""
	if status == BLOCK:
		return contractProblem(report, subcommand, status, empty=("problems",), lists=("findings",))
	problem = contractProblem(report, subcommand, status, empty=("findings", "problems"))
	if problem or status != SKIPPED:
		return problem
	return warningsProblem(report)


def runSecurityGate(cwd, files, binary=None, rangeText=None):
	"""Runs every configured subcommand over the input (the range when rangeText is given, else files, paths relative to
	cwd); returns a SecurityResult. No files and no range is a pass with nothing to scan.

	Exit 2 (or any exit code that is neither pass, block nor the skip code, a start failure) stops the run at once
	with the error. Blocks are collected from every subcommand, so the developer gets all findings in one message. A skip
	(the skip code with status skipped and its warnings) is collected too: the other subcommands still run, and the gate
	passes with the warnings in its message, or blocks with them when a subcommand blocks. A pass, block or skip whose report
	breaks the contract (reportProblem) is an error.
	"""
	if not files and rangeText is None:
		return SecurityResult(PASS, "no changed files to scan")
	program = binary or binaryPath()
	codes = config.exitCodeMap("driver_security_gate_exit_codes")
	statusOfCode = {codes["pass"]: PASS, codes["block"]: BLOCK, codes["skipped"]: SKIPPED}
	blocks = []
	skips = []
	for subcommand in config.driverValue("driver_security_gate_subcommands"):
		try:
			git.requireTrusted(cwd)  # the binary runs git in an isolated environment of its own; the pointer is ours to check
			done = adapter.runGateProcess([program, subcommand, *inputArgs(cwd, files, rangeText)], cwd=cwd)
		except (git.GitError, OSError, subprocess.SubprocessError) as error:
			return SecurityResult(ERROR, f"security-gate {subcommand}: cannot run {program}: {error}")
		status = statusOfCode.get(done.returncode)
		if status is None:
			return SecurityResult(ERROR, f"security-gate {subcommand}: exit {done.returncode}: {problemText(done)}")
		report = parseReport(done.stdout)
		problem = reportProblem(report, subcommand, status)
		if problem:
			return SecurityResult(ERROR, f"security-gate {subcommand}: exit {done.returncode}: {problem}")
		if status == SKIPPED:
			skips.extend(report["warnings"])
		elif status == BLOCK:
			blocks.append(f"{subcommand}: {json.dumps(report['findings'], sort_keys=True)}")
	if blocks:
		message = "security-gate findings: " + "; ".join(blocks)
		return SecurityResult(BLOCK, "\n".join([message, *skips]) if skips else message)
	return SecurityResult(PASS, "\n".join(skips))


def isGone(root, path):
	"""True when git has nothing to commit at path (relative to root): no entry there, or a directory on the way to it that
	is now a link or a file. A link at path itself is an entry, wherever it points. Any other failure to read it is no proof
	that it is gone: the binary gets the path and says what is wrong."""
	entry = pathlib.Path(root)
	parts = pathlib.PurePath(path).parts
	for depth, name in enumerate(parts, start=1):
		entry /= name
		try:
			mode = entry.lstat().st_mode
		except (FileNotFoundError, NotADirectoryError):
			return True
		except OSError:
			return False
		if depth < len(parts) and stat.S_ISLNK(mode):
			return True
	return False


def scanChanges(cwd, binary=None):
	"""The gate of the changes in cwd, read from the current change source (change_source.current): the uncommitted change
	(the changed paths of git status that are not gone, each passed with its own --path), or after a merge the committed range
	(--repo and --range, the binary reads its commits).

	A deleted file (and the old path of a rename) has nothing to scan, and the binary refuses a path that does not exist, so
	those paths are not passed (isGone). A symlink is passed, dangling or not: the binary scans its text and never follows it.
	"""
	source = change_source.current()
	files = sorted({change["path"] for change in source.changes(cwd) if not isGone(cwd, change["path"])})
	return runSecurityGate(cwd, files, binary, source.rangeOf(cwd))
