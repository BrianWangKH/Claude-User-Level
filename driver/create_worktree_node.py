"""The create-worktree node of the driver, and the one implementation of creating a topic's branch and worktree: the node
calls createWorktree in-process, and skills/new-worktree/new-worktree.sh runs main() (the new-worktree hook runs the script
outside the sandbox, with the same checks).

createWorktree makes the branch from the target branch (the configured one, or the argument), at <parent of the main
checkout>/worktrees/<topic>, records the target and copies cost history for interactive sessions only. Origin is fetched first in origin flow mode
(driver.git.fetchBeforeWork; nothing in local mode); a failed fetch stops everything before any change. It refuses, before
it changes anything: a run from a worktree, a missing worktrees dir, a target that does not exist, an existing path, a
branch that exists locally or on origin.

Exit codes (driver_create_worktree_exit_codes): created 0, refused 1 (stderr: FAIL: <reason>), usage 2 (stderr: the usage
line), error 3 (a failed fetch, an unreadable flow mode or a git step that could not run; stderr: the reason).

The node's runner is runner(cwd, *args) -> GateRun(code, stdout, stderr), with args = (branch[, target]); the default is
inProcessRunner (fetch and flowMode are its injected seams). Outcomes: created (exit 0, and the printed worktree and plan
paths are the expected ones, the worktree exists as a directory), refused (exit 1 with its FAIL line, or a branch or target
refused before any call), error (any other exit, an output that is not the one expected, missing or mistyped input).
Only created lets the flow go on.

State keys read: main_dir (the main checkout), branch (type/scope/topic), target (optional; absent or empty means none).
State keys written: create_status and message (every outcome); and on created only: cwd (the new worktree's path), topic
(the branch's last part), plan_path (the plan file in the worktree).
"""

import os
import re
import sys

from driver import config
from driver import git as driverGit
from driver.git import GitError, fetchBeforeWork, runTool
from driver.local_merge_node import GateError, GateRun

CREATED = "created"
REFUSED = "refused"
ERROR = "error"


class Refused(Exception):
	"""A precondition failed: the FAIL line of the output, after the stderr lines (detail) that say why."""

	def __init__(self, message, detail=""):
		super().__init__(message)
		self.detail = detail


def exitCodes():
	return config.exitCodeMap("driver_create_worktree_exit_codes")


def costSnapshot(mainRoot, path):
	"""The cost-history copy for the worktree's session (cost-history.py snapshot <path>): a GitError on failure."""
	code, _, stderr = runTool(mainRoot, config.driverValue("driver_flow_mode_python"),
		driverGit.srcFile("driver_worktree_cost_snapshot_script"), "snapshot", path)
	if code != 0:
		raise GitError(stderr.strip() or f"exit {code}")


def _verify(mainRoot, ref):
	code, _, _ = runTool(mainRoot, "git", "-C", mainRoot, "rev-parse", "--verify", "--quiet", ref)
	return code == 0


def _mainRootOf(cwd):
	"""The main checkout's root for a run from cwd; a run from a worktree, or outside a repo, is refused."""
	try:
		gitDir, common = driverGit.commonDirOf(cwd)
	except GitError:
		raise Refused("not inside a git repo")
	if gitDir != common:
		raise Refused("run this from the main checkout, not a worktree")
	return os.path.dirname(common)


def recordWorktree(mainRoot, path, base, interactive):
	try:
		driverGit.homeconfig(mainRoot, "record-target-branch", path, base)
	except GitError:
		raise Refused("could not create target branch record")
	try:
		if interactive:
			costSnapshot(mainRoot, path)
	except GitError:
		raise Refused("cost history copy failed")


def _createOrRefuse(cwd, branch, target, fetch, flowMode, interactive):
	codes = exitCodes()
	branchPattern = config.driverValue("driver_create_worktree_branch_pattern")
	targetPattern = config.driverValue("driver_create_worktree_target_pattern")
	if re.fullmatch(branchPattern, branch or "") is None or (target and re.fullmatch(targetPattern, target) is None):
		return GateRun(codes["usage"], "", config.driverValue("driver_create_worktree_usage") + "\n")
	mainRoot = _mainRootOf(cwd)
	# git deletes <common dir>/worktrees when its last worktree is removed; a sandboxed session then sees it as an empty
	# read-only mount and can't create a worktree, so it is made here, outside the sandbox.
	os.makedirs(os.path.join(driverGit.commonDirOf(mainRoot)[1], "worktrees"), exist_ok=True)
	mode = (flowMode or driverGit.flowModeOf)(mainRoot)
	failure = fetchBeforeWork(mainRoot, fetch, lambda _cwd: mode)
	if failure is not None:
		raise GitError(failure)
	try:
		base = driverGit.homeconfig(mainRoot, "target-branch", ".", *([target] if target else [])).strip()
	except GitError as error:
		raise Refused("cannot resolve target branch", f"{error}\n")
	local = mode == config.driverValue("driver_fetch_origin_local_mode")
	baseRef = f"refs/heads/{base}" if local else f"refs/remotes/origin/{base}"
	if not _verify(mainRoot, baseRef):
		raise Refused(f"target branch {base} does not exist ({baseRef})")
	worktreesDir = os.path.join(os.path.dirname(mainRoot), config.driverValue("driver_create_worktree_dir_name"))
	if not os.path.isdir(worktreesDir):
		raise Refused(f"{worktreesDir} does not exist; ask the user to create it (this script never creates it)")
	topic = branch.rsplit("/", 1)[-1]
	path = os.path.join(worktreesDir, topic)
	if os.path.lexists(path):
		raise Refused(f"{path} already exists")
	if _verify(mainRoot, f"refs/heads/{branch}"):
		raise Refused(f"branch {branch} already exists locally (finish-worktree keeps merged branches; if it is merged "
			f"into {base}, delete it in your terminal: git branch -D {branch})")
	if _verify(mainRoot, f"refs/remotes/origin/{branch}"):
		raise Refused(f"branch {branch} already exists on origin")
	# --no-track: no upstream (a branch tracking origin/<target> could push to the wrong place).
	try:
		driverGit.git(mainRoot, "worktree", "add", "--quiet", "--no-track", "-b", branch, path, baseRef)
	except GitError:
		raise Refused("git worktree add failed")
	recordWorktree(mainRoot, path, base, interactive)
	short = driverGit.git(mainRoot, "rev-parse", "--short", baseRef).strip()
	out = (f"OK: created {branch} from {base} ({short})\nworktree: {path}\nplan:     {path}/plans/{topic}.md\n"
		f"start:    /feature-flow {topic}\n")
	return GateRun(codes["created"], out, "")


def createWorktree(cwd, branch, target="", fetch=None, flowMode=None, *, interactive=True):
	"""The whole job (module doc): a GateRun with the exit code, the output and the stderr of the run. cwd is the main
	checkout, or a path in it. fetch(cwd) -> (ok, detail) and flowMode(cwd) -> mode are the seams of origin fetches."""
	codes = exitCodes()
	try:
		return _createOrRefuse(cwd, branch, target, fetch, flowMode, interactive)
	except Refused as refusal:
		return GateRun(codes["refused"], "", f"{refusal.detail}FAIL: {refusal}\n")
	except GitError as error:
		return GateRun(codes["error"], "", f"{error}\n")


def inProcessRunner(fetch=None, flowMode=None):
	"""The default runner: createWorktree in-process, with the given fetch and flow-mode seams."""

	def run(cwd, *args):
		return createWorktree(cwd, *args, fetch=fetch, flowMode=flowMode, interactive=False)

	return run


def labelledLine(text, label):
	"""The rest of the first line that starts with label, stripped; None when no line does."""
	for line in text.splitlines():
		if line.startswith(label):
			return line[len(label):].strip()
	return None


def failLineOf(text):
	"""The FAIL line (stripped), or None."""
	prefix = config.driverValue("driver_create_worktree_output_labels")["fail"]
	for line in text.splitlines():
		if line.startswith(prefix):
			return line.strip()
	return None


def _text(value):
	return isinstance(value, str) and value != ""


def inputsOf(state):
	"""main_dir and branch (required, non-empty text) and target (None or empty when absent, else text)."""
	mainDir, branch, target = state.get("main_dir"), state.get("branch"), state.get("target")
	if not _text(mainDir) or not _text(branch):
		raise GateError("main_dir or branch is missing from the state")
	if target is not None and not isinstance(target, str):
		raise GateError("target is not text")
	return mainDir, branch, target or ""


class Refusal(Exception):
	"""The node refuses the input before any call."""


def checkedInputs(state):
	"""The inputs, with the branch and the target checked against their patterns: a refusal before any call."""
	mainDir, branch, target = inputsOf(state)
	branchPattern = config.driverValue("driver_create_worktree_branch_pattern")
	if re.fullmatch(branchPattern, branch) is None:
		raise Refusal(f"branch {branch} is not type/scope/topic (pattern {branchPattern})")
	targetPattern = config.driverValue("driver_create_worktree_target_pattern")
	if target and re.fullmatch(targetPattern, target) is None:
		raise Refusal(f"target {target} does not match {targetPattern}")
	return mainDir, branch, target


def createdUpdate(run, mainDir, branch):
	"""The update of exit 0: the printed worktree and plan must be the expected ones, and the worktree must exist."""
	labels = config.driverValue("driver_create_worktree_output_labels")
	worktree = labelledLine(run.stdout, labels["worktree"])
	plan = labelledLine(run.stdout, labels["plan"])
	if not worktree or not plan:
		raise GateError("create-worktree printed no worktree or plan line")
	topic = branch.rsplit("/", 1)[-1]
	expected = os.path.join(os.path.dirname(os.path.realpath(mainDir)),
		config.driverValue("driver_create_worktree_dir_name"), topic)
	if os.path.realpath(worktree) != os.path.realpath(expected):
		raise GateError(f"create-worktree printed the worktree {worktree}, not the expected {expected}")
	if not os.path.isdir(expected):
		raise GateError(f"the worktree {expected} does not exist as a directory")
	planFile = os.path.join(expected, config.driverValue("driver_create_worktree_plan_dir"), f"{topic}.md")
	if os.path.realpath(plan) != os.path.realpath(planFile):
		raise GateError(f"create-worktree printed the plan {plan}, not the expected {planFile}")
	return {"create_status": CREATED, "message": "", "cwd": os.path.realpath(expected), "topic": topic,
		"plan_path": os.path.realpath(planFile)}


def resultOf(run, mainDir, branch):
	"""The node's update for the run: exit 0 created, exit 1 refused with its FAIL line; any other exit, or an exit 1
	without a FAIL line, is an error."""
	codes = exitCodes()
	if run.code == codes["created"]:
		return createdUpdate(run, mainDir, branch)
	if run.code == codes["refused"]:
		fail = failLineOf(run.stderr)
		if fail is None:
			raise GateError(f"create-worktree exit {run.code} with no FAIL line")
		raise Refusal(fail)
	raise GateError(f"create-worktree: exit {run.code}: {run.stderr.strip() or 'no message'}")


def createUpdate(state, run):
	mainDir, branch, target = checkedInputs(state)
	args = [branch, *([target] if target else [])]
	return resultOf(run(mainDir, *args), mainDir, branch)


def makeCreateWorktreeNode(runner=None, fetch=None, flowMode=None):
	"""The create-worktree node: writes create_status (created, refused or error) and message; created also writes cwd, topic
	and plan_path. Only created lets the flow go on. The fetch of origin is the logic's (createWorktree), in origin mode."""
	run = runner or inProcessRunner(fetch, flowMode)

	def node(state):
		try:
			return createUpdate(state, run)
		except Refusal as refusal:
			return {"create_status": REFUSED, "message": str(refusal)}
		except (GateError, GitError) as error:
			return {"create_status": ERROR, "message": str(error)}

	return node


def main(argv, cwd=None):
	"""The skill script's entry: argv is (branch[, target]), run from the main checkout. Prints the output, returns the code."""
	codes = exitCodes()
	if not 1 <= len(argv) <= 2:
		sys.stderr.write(config.driverValue("driver_create_worktree_usage") + "\n")
		return codes["usage"]
	run = createWorktree(cwd or os.getcwd(), *argv)
	sys.stdout.write(run.stdout)
	sys.stderr.write(run.stderr)
	return run.code


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
