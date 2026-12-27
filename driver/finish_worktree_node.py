"""The finish-worktree node of the driver, and the one implementation of finishing a topic: the node calls finishWorktree
in-process, and skills/finish-worktree/finish-worktree.sh runs main() (the finish-worktree hook runs the script with --remove
outside the sandbox, with the same checks).

finishWorktree checks that the topic's worktree can be removed and removes it: merged into its recorded target, clean (the
one clean rule, scripts/clean_worktree.py, decides), not the main checkout, not inside a sandbox mount, and, in origin flow
mode, after a fresh fetch of origin (driver.git.fetchBeforeWork; nothing in local mode). Without remove it only checks. With
remove it checks again, records the merge in the queue, removes the worktree (the branch is kept), and records the finish
once the path is really gone (local mode only: the queue is local-mode bookkeeping).

Exit codes (driver_finish_worktree_exit_codes): ready 0 (the check passed, or the removal went through with its REMOVED
line), not_ready 1 (stderr: FAIL: <reason>; nothing removed, or the removal failed part-way), usage 2, error 3 (a failed
fetch, an unreadable flow mode, or a helper that could not run; stderr: the reason).

The node's runner is runner(cwd, *args) -> GateRun(code, stdout, stderr), with args = (topic) for the check and (topic,
"--remove") for the removal; the default is inProcessRunner (fetch, flowMode and cleanRule are its seams).

Outcomes (finish_status): removed (the check exit 0, then the removal exit 0 with a REMOVED line), not_ready (the check
exit 1: its FAIL line is the message, nothing removed), skipped (merge_status is not the value that allows the run: no
call), error (any other exit or body; a failed removal says the worktree may be half removed). Only removed counts as a
removal.

State keys read: main_dir, topic (else branch), merge_status. State keys written: finish_status, message (the REMOVED line,
the FAIL line, or the reason), branch_cleanup_hint (the printed command that deletes merged branches: text only, never run
here; empty when none is printed), and cost_status and cost_message when a recorder is given.
"""

import os
import sys
from typing import NamedTuple

from driver import config
from driver import git as driverGit
from driver.git import GitError, fetchBeforeWork, runTool
from driver.local_merge_node import GateError, GateRun

REMOVED = "removed"
NOT_READY = "not_ready"
SKIPPED = "skipped"
ERROR = "error"
HALF_REMOVED = "the worktree may be half removed: check git worktree list and the worktree directory"
MOUNTINFO = "/proc/self/mountinfo"


class Refused(Exception):
	"""A precondition failed: the FAIL line of the output, with the stdout and the stderr lines printed before it. Nothing is
	removed."""

	def __init__(self, message, stdout="", detail=""):
		super().__init__(message)
		self.stdout = stdout
		self.detail = detail


class FinishResult(NamedTuple):
	status: str
	message: str
	hint: str  # the printed branch-cleanup command, or "" when none


def exitCodes():
	return config.exitCodeMap("driver_finish_worktree_exit_codes")


def _text(value):
	return isinstance(value, str) and value != ""


def _queue(mainRoot, command, *args):
	"""wt_queue.py <command> <main checkout> <args> (the local queue's records): (return code, stdout, stderr)."""
	return runTool(mainRoot, config.driverValue("driver_flow_mode_python"), driverGit.srcFile("driver_worktree_queue_script"),
		command, mainRoot, *args)


def _recordOrRefuse(mainRoot, command, reason, *args):
	code, _, _ = _queue(mainRoot, command, *args)
	if code != 0:
		raise Refused(reason)


def _sandboxMountInside(path):
	"""True when a mount point sits inside the worktree (a sandboxed process can't remove it)."""
	prefix = path + os.sep
	try:
		with open(MOUNTINFO, encoding="utf-8") as handle:
			fields = [line.split(" ") for line in handle]
	except OSError:
		return False
	return any(len(parts) > 4 and parts[4].startswith(prefix) for parts in fields)


def _cleanOrRefuse(mainRoot, path, cleanRule):
	"""The one clean rule: exit 0 is clean; exit 1 is not clean (refused, the rule's entries printed); any other code is a
	rule that could not run (refused: nothing is judged here)."""
	code, out, _ = runTool(mainRoot, config.driverValue("driver_flow_mode_python"), cleanRule, path)
	if code == 1:
		raise Refused(f"{path} has uncommitted changes or untracked files", out)
	if code != 0:
		raise Refused(f"cannot run the clean rule ({cleanRule}): exit {code}; {path} is not removed")
	return out


def _removedOutput(mainRoot, path, branch, base):
	"""The REMOVED line and the printed command that deletes merged branches (the branch is kept)."""
	marker = config.driverValue("driver_finish_worktree_removed_marker")
	hint = config.driverValue("driver_finish_worktree_hint_marker")
	kept = base[len("origin/"):] if base.startswith("origin/") else base
	command = (f"git -C {mainRoot} branch --merged {base} --format='%(refname:short) %(worktreepath)' | "
		f"awk '$1!=\"{kept}\" && $2==\"\"{{print $1}}' | xargs -r git -C {mainRoot} branch -D")
	return (f"{marker} worktree {path} (branch {branch} kept)\n"
		f"{hint} whenever convenient, in your terminal (only branches merged into {base} are listed):\n{command}\n")


def _goneOrRefuse(mainRoot, topic, remove):
	"""No registered worktree for topic: a merged record whose worktree is gone can be finished here (wt_queue.py
	finish-check names what stops it)."""
	name = topic.rsplit("/", 1)[-1]
	code, out, err = _queue(mainRoot, "finish-check", name)
	if code != 0:
		raise Refused(f"no worktree for {topic}: {(out + err).strip()}")
	gonePath = out.strip()
	marker = config.driverValue("driver_finish_worktree_removed_marker")
	if not remove:
		return GateRun(exitCodes()["ready"], f"OK: {name} is merged into its recorded target and its worktree is gone; "
			"--remove records the finish.\n", "")
	_recordOrRefuse(mainRoot, "finish", f"could not record the finish for {name}", name)
	return GateRun(exitCodes()["ready"], f"{marker} worktree {gonePath} (already gone; finish recorded, branch {name} kept)\n",
		"")


def _removeOrRefuse(mainRoot, topic, remove, fetch, flowMode, cleanRule):
	path, branch = driverGit.worktreeFor(mainRoot, topic)
	if not path:
		return _goneOrRefuse(mainRoot, topic, remove)
	if path == mainRoot:
		raise Refused(f"{topic} is the main checkout")
	driverGit.trustWorktree(mainRoot, path)  # also for a run from the command line, where no graph node did it
	if os.path.isdir(path):  # a directory that is gone has no pointer to judge: the mode read below says so
		driverGit.requireTrusted(path)
	try:
		mode = (flowMode or driverGit.flowModeOf)(path)
	except GitError:
		raise Refused("no valid flow mode (homeconfig.py flow-mode)")
	local = mode == config.driverValue("driver_fetch_origin_local_mode")
	failure = fetchBeforeWork(mainRoot, fetch, lambda _cwd: mode)
	if failure is not None:
		raise GitError(failure)
	base = driverGit.targetBranchOf(mainRoot, path)
	if base is None:
		raise Refused("cannot find the target branch (base-ref.sh)")
	if not driverGit.isAncestor(mainRoot, branch, base):
		raise Refused(f"{branch} is not merged into {base} yet")
	ruleOut = _cleanOrRefuse(mainRoot, path, cleanRule)
	if not remove:
		return GateRun(exitCodes()["ready"], ruleOut + f"OK: {branch} is merged into {base} and {path} is clean.\n", "")
	if _sandboxMountInside(path):
		raise Refused(f"{path} contains sandbox mount points; removal must run outside the sandbox (the finish-worktree "
			"hook does this)")
	name = os.path.basename(path)
	if local:
		_recordOrRefuse(mainRoot, "complete", "could not persist verified queue completion before cleanup", name)
	try:
		driverGit.git(mainRoot, "worktree", "remove", "--force", path)
	except GitError:
		raise Refused(f"git worktree remove failed for {path}")
	try:
		os.makedirs(os.path.join(driverGit.commonDirOf(mainRoot)[1], "worktrees"), exist_ok=True)
	except OSError:
		raise Refused("worktree removed, but recreating .git/worktrees failed")
	if local:
		if os.path.exists(path):
			raise Refused(f"git worktree remove left {path} on disk; the finish is not recorded")
		_recordOrRefuse(mainRoot, "finish", "worktree removed, but its finish could not be recorded (finish again to record "
			"it)", name)
		_recordOrRefuse(mainRoot, "tick", "worktree removed, but the queue tick failed")
	return GateRun(exitCodes()["ready"], _removedOutput(mainRoot, path, branch, base), "")


def mainRootOf(cwd):
	"""The main checkout's root for a run from cwd; a run from a worktree, or outside a repo, is refused."""
	try:
		gitDir, common = driverGit.commonDirOf(cwd)
	except GitError:
		raise Refused("not inside a git repo")
	if gitDir != common:
		raise Refused("run this from the main checkout, not a worktree")
	return os.path.dirname(common)


def finishWorktree(cwd, target, remove=False, fetch=None, flowMode=None, cleanRule=None):
	"""The whole job (module doc): a GateRun with the exit code, the output and the stderr of the run. cwd is the main
	checkout, or a path in it. target is the topic (or its branch). cleanRule is the rule's script (default: the configured
	one); fetch(cwd) and flowMode(cwd) are the seams of origin fetches and mode reads."""
	codes = exitCodes()
	rule = cleanRule or driverGit.srcFile("driver_worktree_clean_rule_script")
	try:
		return _removeOrRefuse(mainRootOf(cwd), target, remove, fetch, flowMode, rule)
	except Refused as refusal:
		return GateRun(codes["not_ready"], refusal.stdout, f"{refusal.detail}FAIL: {refusal}\n")
	except GitError as error:
		return GateRun(codes["error"], "", f"{error}\n")


def inProcessRunner(fetch=None, flowMode=None, cleanRule=None):
	"""The default runner: finishWorktree in-process. args: (topic) checks; (topic, "--remove") checks and removes."""

	def run(cwd, *args):
		return finishWorktree(cwd, args[0], remove=len(args) > 1 and args[1] == "--remove", fetch=fetch, flowMode=flowMode,
			cleanRule=cleanRule)

	return run


def _hintOf(text, marker):
	"""The line after the line that starts with marker (the printed command), stripped; "" when there is none."""
	lines = text.splitlines()
	for index, line in enumerate(lines):
		if line.startswith(marker) and index + 1 < len(lines):
			return lines[index + 1].strip()
	return ""


def _lineStarting(text, prefix):
	for line in text.splitlines():
		if line.startswith(prefix):
			return line
	return None


def _reasonOf(run):
	"""The FAIL line of the run when it printed one, else its stderr, else the exit code."""
	failLine = _lineStarting(run.stderr, config.driverValue("driver_finish_worktree_fail_marker"))
	if failLine is not None:
		return failLine
	return run.stderr.strip() or f"exit {run.code} with no reason"


def _checkOf(run):
	"""The check's run as a FinishResult when it is not ready (or an error), else None: exit 0 goes on to the removal."""
	codes = exitCodes()
	if run.code == codes["ready"]:
		return None
	if run.code == codes["not_ready"]:
		return FinishResult(NOT_READY, _reasonOf(run), "")
	return FinishResult(ERROR, f"finish-worktree check: exit {run.code}: {_reasonOf(run)}", "")


def finishWith(state, runner, fetch=None, flowMode=None):
	"""The node's decision as a FinishResult (module doc): merge_status, the check, then the removal."""
	allowed = config.driverValue("driver_finish_worktree_merge_status")
	if state.get("merge_status") != allowed:
		return FinishResult(SKIPPED, f"merge_status is {state.get('merge_status')!r}, not {allowed!r}: nothing to finish", "")
	topic = state.get("topic") or state.get("branch")
	mainDir = state.get("main_dir")
	if not _text(topic) or not _text(mainDir):
		return FinishResult(ERROR, "no topic (or branch) or main_dir in the state", "")
	try:
		check = runner(mainDir, topic)
	except GateError as error:
		return FinishResult(ERROR, str(error), "")
	refused = _checkOf(check)
	if refused is not None:
		return refused
	marker = config.driverValue("driver_finish_worktree_removed_marker")
	try:
		removal = runner(mainDir, topic, config.driverValue("driver_finish_worktree_remove_flag"))
	except GateError as error:
		return FinishResult(ERROR, f"{error}; {HALF_REMOVED}", "")
	if removal.code != exitCodes()["ready"]:
		return FinishResult(ERROR, f"finish-worktree removal: exit {removal.code}: {_reasonOf(removal)}; {HALF_REMOVED}", "")
	removed = _lineStarting(removal.stdout, marker)
	if removed is None:
		return FinishResult(ERROR, f"finish-worktree removal exited 0 with no {marker} line; {HALF_REMOVED}", "")
	hint = _hintOf(removal.stdout, config.driverValue("driver_finish_worktree_hint_marker"))
	return FinishResult(REMOVED, removed, hint)


def costUpdate(state, recorder):
	"""The run's cost record as state keys (cost_status, cost_message). A failure is reported here and never changes the finish
	result: the run's worktree is still removed, and the progress file stays so the record can be written again."""
	try:
		total = recorder(state)
		return {"cost_status": config.driverValue("driver_cost_recorded_status"),
			"cost_message": f"{total['sessions']} sessions, ${total['usd']:.2f}"}
	except Exception as error:  # noqa: BLE001 - a recording failure never loses the run or its finish result
		reason = config.driverValue("driver_cost_failed_reason")
		return {"cost_status": "error", "cost_message": f"{reason}: {error}; the finish result is unchanged"}


def makeFinishWorktreeNode(runner=None, fetch=None, flowMode=None, recorder=None):
	"""The finish-worktree node: writes finish_status, message and branch_cleanup_hint. Only removed counts as a removal.
	The fetch of origin is the logic's (finishWorktree), in origin mode; a failed fetch is an error and nothing is removed.
	recorder (state -> the run's total, raising on failure; None = no cost record): called on every finish that is not
	skipped, so the record holds the run as far as it has got; its outcome is cost_status and cost_message."""
	run = runner or inProcessRunner(fetch, flowMode)

	def node(state):
		result = finishWith(state, run)
		update = {"finish_status": result.status, "message": result.message, "branch_cleanup_hint": result.hint}
		if recorder is not None and result.status != SKIPPED:
			update.update(costUpdate(state, recorder))
		return update

	return node


def main(argv, cwd=None):
	"""The skill script's entry: argv is (topic) to check, or (topic, --remove) to check and remove, run from the main
	checkout. Prints the output, returns the code."""
	codes = exitCodes()
	if not 1 <= len(argv) <= 2 or (len(argv) == 2 and argv[1] != config.driverValue("driver_finish_worktree_remove_flag")):
		sys.stderr.write("usage: bash finish-worktree.sh <topic | type/scope/topic> [--remove]\n")
		return codes["usage"]
	run = finishWorktree(cwd or os.getcwd(), argv[0], remove=len(argv) == 2)
	sys.stdout.write(run.stdout)
	sys.stderr.write(run.stderr)
	return run.code


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
