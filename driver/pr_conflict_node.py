"""The pr-conflict node of the driver, and the one implementation of checking a topic against its target branch: the
skill script scripts/pr-conflict.sh runs main(), and the pr-conflict hook runs that script outside the sandbox
(the sandbox has no network), with the same checks.

checkConflict asks whether the topic's branch conflicts with its target branch (base-ref.sh of its worktree, in its flow
mode), without touching any working tree (git merge-tree). From the main checkout in origin flow mode it fetches origin
first (driver.git.fetchBeforeWork); a failed fetch is a refusal and nothing is checked. With --local (the wrap-up check,
run in the worktree) it neither fetches nor needs the main checkout: it uses what the main checkout last fetched. It
refuses, before anything is printed except the warning below: a run outside a repo, a run from a worktree without
--local, a topic with no worktree, a target branch base-ref.sh cannot give, and a merge-tree that cannot run.

Outputs (stdout): MERGED (the branch is contained in the target: merged, or no commits yet), OK (the target has not moved
since the branch last merged it, or the branch merges cleanly), CONFLICT (the branch, the target, the worktree and the files
git merge-tree lists). A WARN line comes first when the worktree has uncommitted tracked changes (they are not part of
the check; the check goes on).

Exit codes (driver_pr_conflict_exit_codes): checked 0 (a CONFLICT is a normal result), refused 1 (stderr: FAIL: <reason>),
usage 2 (stderr: the usage line), error 3 (an unreadable flow mode or a helper that could not run; stderr: the reason).

This node has no graph wiring yet; its callers are the skill script (main) and the pr-conflict hook.
"""

import os
import sys

from driver import config
from driver import git as driverGit
from driver.git import GitError, fetchBeforeWork, runTool
from driver.local_merge_node import GateRun


class Refused(Exception):
	"""A precondition failed: the FAIL line of the output, after the stdout lines printed before it (the warning)."""

	def __init__(self, message, stdout=""):
		super().__init__(message)
		self.stdout = stdout


def exitCodes():
	return config.exitCodeMap("driver_pr_conflict_exit_codes")


def _repoOf(cwd):
	"""(git dir, common git dir) of the repository at cwd; a run outside one is refused."""
	try:
		return driverGit.commonDirOf(cwd)
	except GitError:
		raise Refused("not inside a git repo")


def _fetchOrigin(cwd, fetch, flowMode):
	"""The origin fetch of the check (a no-op in local mode); a failed fetch is a refusal."""
	failure = fetchBeforeWork(cwd, fetch, flowMode)
	if failure is not None:
		raise Refused(failure)


def _warningFor(cwd, path):
	"""The WARN line when the worktree has uncommitted tracked changes, else ""."""
	_, out, _ = runTool(cwd, "git", "-C", path, "status", "--porcelain", "--untracked-files=no")
	if not out.strip():
		return ""
	return f"WARN: {path} has uncommitted changes; they are not part of this check.\n"


def _conflictText(cwd, path, branch, base, mergeTreeOut):
	"""The CONFLICT block: the branch and target (the target's short sha), the worktree, and the files merge-tree lists."""
	_, short, _ = runTool(cwd, "git", "rev-parse", "--short", base)
	lines = [f"CONFLICT: {branch} vs {base} ({short.strip()})", f"worktree: {path}", "files:"]
	lines += [f"  {name}" for name in mergeTreeOut.splitlines()[1:]]
	return "\n".join(lines) + "\n"


def _check(cwd, target, local, fetch, flowMode):
	"""The whole check (module doc): the stdout text of a checked run, or a Refused."""
	gitDir, common = _repoOf(cwd)
	if not local:
		if gitDir != common:
			raise Refused("run this from the main checkout, or pass --local in a worktree")
		_fetchOrigin(cwd, fetch, flowMode)
	path, branch = driverGit.worktreeFor(cwd, target)
	if not path:
		raise Refused(f"no worktree for {target}")
	driverGit.trustWorktree(os.path.dirname(common), path)
	base = driverGit.targetBranchOf(cwd, path)
	if base is None:
		raise Refused("cannot find the target branch (base-ref.sh)")
	if driverGit.isAncestor(cwd, branch, base):
		return f"MERGED: {branch} is contained in {base} (merged, or no commits yet); nothing to resolve.\n"
	if driverGit.isAncestor(cwd, base, branch):
		return f"OK: {base} has not moved since {branch} last merged it; no conflict.\n"
	warning = _warningFor(cwd, path)
	code, out, _ = runTool(cwd, "git", "merge-tree", "--write-tree", "--name-only", "--no-messages", base, branch)
	if code == 0:
		return warning + f"OK: {branch} merges cleanly into {base}; GitHub can merge it, no merge commit needed.\n"
	if code == 1:
		return warning + _conflictText(cwd, path, branch, base, out)
	raise Refused(f"git merge-tree failed (exit {code})", warning)


def checkConflict(cwd, target, local=False, fetch=None, flowMode=None):
	"""The whole job (module doc): a GateRun with the exit code, the output and the stderr of the run. cwd is the main
	checkout, or a path in a worktree (then local should be True). fetch(cwd) -> (ok, detail) and flowMode(cwd) -> mode are
	the seams of the origin fetch and the mode read."""
	codes = exitCodes()
	try:
		return GateRun(codes["checked"], _check(cwd, target, local, fetch, flowMode), "")
	except Refused as refusal:
		return GateRun(codes["refused"], refusal.stdout, f"FAIL: {refusal}\n")
	except GitError as error:
		return GateRun(codes["error"], "", f"{error}\n")


def main(argv, cwd=None):
	"""The skill script's entry: argv is (topic) or (topic, --local), run from the main checkout or a worktree. Prints the
	output, returns the code."""
	codes = exitCodes()
	local = config.driverValue("driver_pr_conflict_local_flag")
	if not argv or not argv[0] or len(argv) > 2 or (len(argv) == 2 and argv[1] != local):
		sys.stderr.write(config.driverValue("driver_pr_conflict_usage") + "\n")
		return codes["usage"]
	run = checkConflict(cwd or os.getcwd(), argv[0], local=len(argv) == 2)
	sys.stdout.write(run.stdout)
	sys.stderr.write(run.stderr)
	return run.code


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
