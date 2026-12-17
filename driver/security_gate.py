"""The security-gate binary (the Rust CLI) as one gate of the driver: this module only runs it and reads its result.

The scanning is done by the binary. For each configured subcommand it runs `<binary> <subcommand> --path <files>` over
the changed files of the uncommitted change, and reads the exit code (pass, block, error) and the JSON report on stdout.
Every value (binary path, subcommands, exit codes) comes from config/home.json; nothing is hard-coded. A run has no time
limit: it ends when the binary ends, or when the person stops the run (the group is killed).
A binary that cannot start, an unknown exit code or an unreadable report is an error: the gate never passes.
A subcommand whose engine, rules or database is not installed exits with the skip code (driver_security_gate_exit_codes
skipped): that is not a block, and it is not an error. The gate passes with the skip warnings in its message, one per item
the scan did not check, so the result never reads as scanned clean.
"""

import json
import pathlib
import subprocess
from typing import NamedTuple

from driver import adapter, change_source, config

PASS = "pass"
BLOCK = "block"
ERROR = "error"


class SecurityResult(NamedTuple):
	status: str
	message: str


def binaryPath():
	"""The configured binary, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_security_gate_binary"))


def parseReport(text):
	"""The JSON object the binary printed, or None when the text is not one."""
	try:
		report = json.loads(text)
	except ValueError:
		return None
	return report if isinstance(report, dict) else None


def inputArgs(cwd, files, rangeText):
	"""The input form of every subcommand: --repo and --range over the committed range (the binary reads the commits, merges
	included), else --path over the files of the uncommitted change."""
	if rangeText is not None:
		return ["--repo", str(cwd), "--range", rangeText]
	return ["--path", *files]


def skipWarnings(report):
	"""The warnings of a skipped run's report (a non-empty list of non-empty strings), or None when there are none."""
	warnings = report.get("warnings") if report is not None else None
	if isinstance(warnings, list) and warnings and all(isinstance(w, str) and w for w in warnings):
		return warnings
	return None


def runSecurityGate(cwd, files, binary=None, rangeText=None):
	"""Runs every configured subcommand over the input (the range when rangeText is given, else files, paths relative to
	cwd); returns a SecurityResult. No files and no range is a pass with nothing to scan.

	Exit 2 (or any exit code that is neither pass, block nor the skip code, a start failure) stops the run at once
	with the error. Blocks are collected from every subcommand, so the developer gets all findings in one message. A skip
	(the skip code with status skipped and its warnings) is collected too: the other subcommands still run, and the gate
	passes with the warnings in its message, or blocks with them when a subcommand blocks. A skip with no warning is an error.
	"""
	if not files and rangeText is None:
		return SecurityResult(PASS, "no changed files to scan")
	program = binary or binaryPath()
	codes = config.exitCodeMap("driver_security_gate_exit_codes")
	blocks = []
	skips = []
	for subcommand in config.driverValue("driver_security_gate_subcommands"):
		try:
			done = adapter.runGateProcess([program, subcommand, *inputArgs(cwd, files, rangeText)], cwd=cwd)
		except (OSError, subprocess.SubprocessError) as error:
			return SecurityResult(ERROR, f"security-gate {subcommand}: cannot run {program}: {error}")
		if done.returncode == codes["pass"]:
			continue
		report = parseReport(done.stdout)
		if done.returncode == codes["skipped"]:
			warnings = skipWarnings(report) if report is not None and report.get("status") == "skipped" else None
			if warnings is None:
				return SecurityResult(ERROR, f"security-gate {subcommand}: exit {done.returncode}: skipped with no warning")
			skips.extend(warnings)
			continue
		if done.returncode == codes["block"] and report is not None:
			blocks.append(f"{subcommand}: {json.dumps(report.get('findings', []), sort_keys=True)}")
			continue
		detail = done.stderr.strip()
		if not detail and report is not None:
			detail = json.dumps(report, sort_keys=True)
		return SecurityResult(ERROR, f"security-gate {subcommand}: exit {done.returncode}: {detail}")
	if blocks:
		message = "security-gate findings: " + "; ".join(blocks)
		return SecurityResult(BLOCK, "\n".join([message, *skips]) if skips else message)
	return SecurityResult(PASS, "\n".join(skips))


def scanChanges(cwd, binary=None):
	"""The gate of the changes in cwd, read from the current change source (change_source.current): the uncommitted change
	(the changed paths of git status that still exist, passed with --path), or after a merge the committed range (--repo and
	--range, the binary reads its commits).

	A deleted file (and the old path of a rename) has nothing to scan, and the binary refuses a path that does not exist
	(security-gate-core input.rs: "does not exist" is an error), so those paths are not passed.
	"""
	source = change_source.current()
	root = pathlib.Path(cwd)
	files = sorted({change["path"] for change in source.changes(cwd) if (root / change["path"]).exists()})
	return runSecurityGate(cwd, files, binary, source.rangeOf(cwd))
