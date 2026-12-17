"""PreToolUse(Bash) [every session]: the commit gate's last step, the CRAP check of the changed code.

For a `git commit` command this step runs the CRAP command (driver/crap_cli.py, the one gate with no CLI of its own) over the
facts file the static step wrote and the merged coverage report the coverage step wrote, both in .hook-only/gates/. The
command judges the changed functions and lines (CRAP, never-executed lines, exclusion markers); the step returns its
JSON result: a block or an error refuses the commit, a pass goes on, and the note of files not in the report is shown.
A commit with no coverage step state (the step did not run) is an error: it is never judged on nothing.

Reads: the hook input; .hook-only/gates/ (facts.json, coverage.json, coverage-state.json).
Writes: nothing.
Output: check(data) returns the refusal, the note, or None.
Fails: closed — an exception of this step denies the commit (hook-entry's pre entry); a command that cannot run, times out,
or prints a report that disagrees with its exit code is an error.
Kind: rule — the CRAP command run on every commit
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import gate_hook  # noqa: E402
import hookonly  # noqa: E402
from driver import config  # noqa: E402

GATE = "crap-gate"
ERROR = gate_hook.ERROR
STATUS_OF_CODE = ("pass", "block", "error")


def stateFile(work, name):
	return os.path.join(work, name)


def arguments(root, work):
	"""The command's argument list from the steps' files, or None when a step did not leave its files."""
	facts = stateFile(work, gate_hook.FACTS_NAME)
	report = stateFile(work, gate_hook.REPORT_NAME)
	state = stateFile(work, gate_hook.STATE_FILE_NAME)
	if not (os.path.isfile(facts) and os.path.isfile(report) and os.path.isfile(state)):
		return None
	data = gate_hook.readJson(state)
	args = ["--repo", root, "--facts", facts, "--coverage", report]
	for path in data.get("missing", []):
		args += ["--missing", path]
	if data.get("derivesTargets"):
		args.append("--derives-targets")
	if data.get("commandHint"):
		args += ["--hint", data["commandHint"]]
	return args


def runCommand(args):
	"""(status, message) of the CRAP command: its JSON report, checked against its exit code (an error on any mismatch)."""
	codes = config.exitCodeMap("driver_crap_exit_codes")
	command = [sys.executable, os.path.join(homepath.HOME_ROOT, config.driverValue("driver_crap_command")), *args]
	# nosemgrep: dangerous-subprocess-use-audit — sys.executable runs the configured installed gate script with argv and shell=False.
	done = subprocess.run(command, capture_output=True, text=True, check=False)
	try:
		report = json.loads(done.stdout)
	except ValueError:
		return ERROR, f"crap command exit {done.returncode}: unreadable report: {done.stderr.strip() or done.stdout.strip()}"
	status = report.get("status") if isinstance(report, dict) else None
	expected = {codes["pass"]: "pass", codes["block"]: "block", codes["error"]: "error"}.get(done.returncode)
	if status not in STATUS_OF_CODE or status != expected:
		return ERROR, f"crap command exit {done.returncode} does not match status {status!r}"
	lines = list(report.get("findings") or []) + list(report.get("problems") or [])
	if report.get("note"):
		lines.append(report["note"])
	return status, "\n".join(lines)


def check(data):
	if not gate_hook.isCommit(data):
		return None
	root = hookonly.gitRoot(data)
	if root is None:
		return None
	work = gate_hook.workDir(root)
	args = arguments(root, work)
	if args is None:
		return gate_hook.commitAnswer(GATE, ERROR, "the static or coverage step left no files for this commit")
	status, message = runCommand(args)
	return gate_hook.commitAnswer(GATE, status, message)
