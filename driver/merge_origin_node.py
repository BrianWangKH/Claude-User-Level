"""The merge-origin node of the driver: merges the topic's base ref into the worktree's branch.

The target is the branch the topic recorded when its worktree was created: the record .hook-only/target-branch (one bare
name and a newline), the same record the merge-origin hook reads. A missing or unreadable record is an error; no target
is ever guessed. A dirty tree is an error too: the merge never runs over uncommitted changes (the commit node runs first).
The ref merged is the one the base-ref script prints for the worktree (baseRefOf; the default runs
scripts/base-ref.sh with the worktree as cwd): origin/<target> in origin (PR) flow mode, which merges
refs/remotes/origin/<target> as it stands after a fetch of origin (git.fetchBeforeWork, run before the ref is read; none in
local mode), and <target> in local mode, which merges refs/heads/<target>. A failed or timed-out fetch is an error.
Any other printed ref is an error; so is a script that exits non-zero, cannot start, times out or prints nothing. The
local branch is never the fallback.
Every git call goes through an injected runner, runner(cwd, *args, stdin=None) -> stdout text, which raises
git.GitError on a failed command; the default is git.git. Outcomes: merged (the merge commit's sha), up_to_date (the
target is already in HEAD: a pass-through, not an error), conflict (the merge stopped with conflicts: it is left in
progress, MERGE_HEAD stays, the conflicted file names are in the message and, from the node, in merge_conflicts), and
error (no target, a dirty tree, an unresolved base ref, or a git failure: never a pass). A merge that failed for any
other reason is aborted.

After the conflict the roles resolve the files. Two more nodes follow, and no role runs git: the conflict-route node
sorts the conflicted files (routeConflicts: developer for source, qa for the guard-paths tests and qaConfig, a decision
for project config) and the merge-complete node (completeMerge) finishes the merge only after it verified that no
conflict marker and no unmerged entry remains; anything unverified is an error, never a commit.
"""

import os
import pathlib
import subprocess
from typing import NamedTuple

from driver import commit_node, config, git, path_rules, role_guard
from driver.merge_conflicts import conflictedPaths, markedPaths, mergeInProgress

MERGED = "merged"
UP_TO_DATE = "up_to_date"
CONFLICT = "conflict"
ERROR = "error"
ROUTED = "routed"
NEEDS_DECISION = "needs-decision"


class MergeResult(NamedTuple):
	status: str
	commit: str  # the merge commit's sha when merged, else ""
	message: str  # the reason on error, the conflicted files on conflict, "" when merged or up to date


class BaseRefError(Exception):
	"""The base ref of the worktree could not be resolved: the script failed, could not run, timed out or printed nothing."""


def targetFromRecord(text):
	"""The target branch named by a record's text, or None when the text is empty or not a plain branch name."""
	name = text.strip()
	if not name or name.startswith("-") or any(char.isspace() for char in name):
		return None
	return name


def readTarget(cwd):
	"""The target branch the topic recorded at creation, or None when the record is missing or unreadable."""
	text = git.readTargetRecord(cwd)
	return None if text is None else targetFromRecord(text)


def dirtyPaths(statusText):
	"""The changed paths of `git status` text that count as uncommitted changes: every path except the driver's own
	state (driver_merge_origin_ignored_dirty_patterns)."""
	ignored = config.driverValue("driver_merge_origin_ignored_dirty_patterns")
	return [path for path in commit_node.statusPaths(statusText)
		if not path_rules.matchesAny(path, ignored)]


def baseRefScriptPath():
	"""The configured base-ref script, relative to the home root (the directory that holds config/)."""
	return str(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_merge_origin_base_ref_script"))


def defaultBaseRef(cwd):
	"""The ref the base-ref script prints for the worktree at cwd: the default baseRefOf. A non-zero exit, a start
	failure, a timeout or an empty output raises BaseRefError, carrying the script's stderr."""
	path = baseRefScriptPath()
	if not os.path.isfile(path):
		raise BaseRefError(f"merge-origin: cannot run {path}: no such file")
	shell = config.driverValue("driver_merge_origin_base_ref_shell")
	timeout = config.driverValue("driver_merge_origin_base_ref_timeout_seconds")
	try:
		# nosemgrep: dangerous-subprocess-use-audit — runs the configured repository helper as a script path without shell interpolation.
		done = subprocess.run([shell, path], cwd=cwd, capture_output=True, text=True, encoding="utf-8",
			errors="replace", timeout=timeout, check=False, env={**os.environ, **git.programEnv(cwd)})
	except (git.GitError, OSError, subprocess.SubprocessError) as error:
		raise BaseRefError(f"merge-origin: cannot run {path}: {error}")
	stderr = done.stderr.strip() or "no stderr"
	if done.returncode != 0:
		raise BaseRefError(f"merge-origin: {path} exit {done.returncode}: {stderr}")
	ref = done.stdout.strip()
	if not ref:
		raise BaseRefError(f"merge-origin: {path} printed no base ref: {stderr}")
	return ref


def resolvedRef(target, ref):
	"""(name, full ref) of a printed ref: origin/<target> is refs/remotes/origin/<target>, <target> is refs/heads/<target>;
	None for any other ref."""
	if ref == f"origin/{target}":
		return ref, f"refs/remotes/origin/{target}"
	if ref == target:
		return ref, f"refs/heads/{target}"
	return None


def mergedRefOf(cwd, baseRefOf=None):
	"""The full ref runMerge merges for the worktree at cwd (the same reads: the recorded target, the base ref). Raises
	git.GitError when the worktree has no target or the base ref is neither of the target's two refs: a diff base that
	cannot be read is an error, never a guess."""
	target = readTarget(cwd)
	if target is None:
		raise git.GitError(config.driverValue("driver_merge_origin_no_target_reason"))
	try:
		ref = (baseRefOf or defaultBaseRef)(cwd)
	except BaseRefError as error:
		raise git.GitError(str(error)) from error
	resolved = resolvedRef(target, ref)
	if resolved is None:
		raise git.GitError(f"merge-origin: base ref {ref!r} is neither origin/{target} nor {target}")
	return resolved[1]


def mergeMessage(name):
	return config.driverValue("driver_merge_origin_message").format(target=name)


def mergeArgs(name, fullRef):
	"""The git arguments of the merge commit: a real merge commit (never fast-forward) of fullRef, the message naming
	name, with the commit node's identity and gpgsign off."""
	author = config.driverValue("driver_commit_author_name")
	email = config.driverValue("driver_commit_author_email")
	return ["-c", f"user.name={author}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
		"merge", "--no-ff", "--no-edit", "-m", mergeMessage(name), fullRef]


def mergeFailed(cwd, failure, runner):
	"""A merge git refused: conflicts are named and the merge is left in progress for the roles to resolve. Any other
	failure is an error, and a merge the driver started is aborted, so the tree is never left half merged by it."""
	gitError = config.driverValue("driver_git_error_reason")
	try:
		files = conflictedPaths(cwd, runner)
		if not files and mergeInProgress(cwd, runner):
			runner(cwd, "merge", "--abort")
	except git.GitError as error:
		return MergeResult(ERROR, "", f"{gitError}: {error}")
	if files:
		return MergeResult(CONFLICT, "", f"{config.driverValue('driver_merge_origin_conflict_reason')}: {', '.join(files)}")
	return MergeResult(ERROR, "", f"{gitError}: {failure}")


def runMerge(cwd, runner=git.git, baseRefOf=None, fetch=None, flowMode=None):
	"""Merges the recorded target into the worktree's branch; a MergeResult. The origin fetch (fetch, flowMode: the injected
	ones, else the defaults of git.fetchBeforeWork) runs before the ref is read. The ref merged is baseRefOf(cwd) (the
	default is defaultBaseRef). Idempotent: once the target is in HEAD the result is up_to_date and no commit is made."""
	gitError = config.driverValue("driver_git_error_reason")
	resolveBase = baseRefOf or defaultBaseRef
	try:
		target = readTarget(cwd)
		if target is None:
			return MergeResult(ERROR, "", config.driverValue("driver_merge_origin_no_target_reason"))
		dirty = dirtyPaths(runner(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
		if dirty:
			return MergeResult(ERROR, "", f"{config.driverValue('driver_merge_origin_dirty_reason')}: {', '.join(dirty)}")
		failure = git.fetchBeforeWork(cwd, fetch, flowMode)
		if failure is not None:
			return MergeResult(ERROR, "", failure)
		try:
			ref = resolveBase(cwd)
		except BaseRefError as error:
			return MergeResult(ERROR, "", str(error))
		resolved = resolvedRef(target, ref)
		if resolved is None:
			return MergeResult(ERROR, "", f"merge-origin: base ref {ref!r} is neither origin/{target} nor {target}")
		name, fullRef = resolved
		targetSha = runner(cwd, "rev-parse", "--verify", "--quiet", f"{fullRef}^{{commit}}").strip()
		baseSha = runner(cwd, "merge-base", "HEAD", targetSha).strip()
		if baseSha == targetSha:
			return MergeResult(UP_TO_DATE, "", "")
		try:
			runner(cwd, *mergeArgs(name, fullRef))
		except git.GitError as failure:
			return mergeFailed(cwd, failure, runner)
		return MergeResult(MERGED, runner(cwd, "rev-parse", "HEAD").strip(), "")
	except git.GitError as error:
		return MergeResult(ERROR, "", f"{gitError}: {error}")


def makeMergeOriginNode(runner=git.git, baseRefOf=None, fetch=None, flowMode=None):
	"""The merge-origin node: returns the state update of runMerge. merge_status is merged, up_to_date, conflict or error;
	a merge that failed is never a pass (the caller routes on merge_status, not on the message). The merge commit goes to
	merge_commit, so the commit node's commit key is not touched. merge_conflicts lists the conflicted files as
	{"path", "status": "conflict"} (empty unless the merge stopped with conflicts, which stay in progress)."""

	def node(state):
		result = runMerge(state["cwd"], runner, baseRefOf, fetch, flowMode)
		update = {"merge_commit": result.commit, "merge_status": result.status, "message": result.message,
			"merge_conflicts": []}
		if result.status == CONFLICT:
			try:
				files = conflictedPaths(state["cwd"], runner)
			except git.GitError as error:
				return {"merge_commit": "", "merge_status": ERROR, "message": f"{config.driverValue('driver_git_error_reason')}: {error}",
					"merge_conflicts": []}
			update["merge_conflicts"] = [{"path": path, "status": CONFLICT} for path in files]
		return update

	return node


class ConflictRoute(NamedTuple):
	roles: tuple  # the roles that resolve the conflicts in the order they run: developer, then qa; () on a decision
	decision: tuple  # the conflicted paths under project config (the owner decides, no role runs); () when routed


def routeConflicts(files, guardPatterns, projectPatterns):
	"""Sorts conflicted paths by the repo's rules (pure, no git). A path under project config (projectPatterns, the role
	guard's list) is a decision for the owner: no role runs, and any such path makes the whole route a decision. A path
	the guard file protects (guardPatterns: the tests and qaConfig keys, matched as classify matches them) goes to qa.
	Any other path is source for the developer. Both kinds give the developer first, then qa."""
	decision, qa, developer = [], [], []
	for path in files:
		if role_guard.matchesAny(path, projectPatterns):
			decision.append(path)
		elif path_rules.matchesAny(path, guardPatterns):
			qa.append(path)
		else:
			developer.append(path)
	if decision:
		return ConflictRoute((), tuple(sorted(decision)))
	roles = []
	if developer:
		roles.append(config.driverValue("driver_merge_conflict_source_role"))
	if qa:
		roles.append(config.driverValue("driver_merge_conflict_test_role"))
	return ConflictRoute(tuple(roles), ())


def conflictRoute(cwd, files, baseRef=None):
	"""routeConflicts with the guard read the way classify reads it (the committed copy at the base, git.readGuard).
	Raises git.GuardUnreadable when the guard cannot be read: no route is guessed."""
	return routeConflicts(files, git.readGuard(cwd, baseRef), role_guard.projectConfigPaths())


def routeUpdate(status, roles, decision, message):
	return {"merge_route": {"status": status, "roles": list(roles), "decision": list(decision)}, "message": message}


def makeConflictRouteNode(baseRef=None):
	"""The conflict-route node: reads the state key merge_conflicts and writes merge_route, {status, roles, decision}, with
	message. status is routed (roles follow), needs-decision (decision names the project config paths; no role) or error
	(no conflicted file known, or the guard cannot be read). An error is never a route."""

	def node(state):
		files = [one["path"] for one in state.get("merge_conflicts") or []]
		if not files:
			return routeUpdate(ERROR, (), (), config.driverValue("driver_merge_conflict_no_files_reason"))
		try:
			route = conflictRoute(state["cwd"], files, baseRef)
		except git.GuardUnreadable as error:
			return routeUpdate(ERROR, (), (), f"{config.driverValue('driver_guard_reason')}: {error}")
		except git.GitError as error:
			return routeUpdate(ERROR, (), (), f"{config.driverValue('driver_git_error_reason')}: {error}")
		if route.decision:
			reason = config.driverValue("driver_merge_conflict_project_config_reason")
			return routeUpdate(NEEDS_DECISION, (), route.decision, f"{reason}: {', '.join(route.decision)}")
		return routeUpdate(ROUTED, route.roles, (), "")

	return node


def completeMerge(cwd, paths, runner=git.git):
	"""Finishes the merge that the conflict left in progress, once the roles resolved the conflicted paths. Nothing is
	committed unless every check holds: a merge is in progress, paths are named, no named file holds a conflict marker,
	and after the named paths are staged no unmerged entry and no gitlink that neither side has remains. The commit uses the merge's own message (MERGE_MSG).
	Any failure is an error and leaves the merge in progress, so the roles can resolve it again; nothing is aborted here."""
	gitError = config.driverValue("driver_git_error_reason")
	unresolved = config.driverValue("driver_merge_conflict_unresolved_reason")
	try:
		if not mergeInProgress(cwd, runner):
			return MergeResult(ERROR, "", config.driverValue("driver_merge_conflict_no_merge_reason"))
		if not paths:
			return MergeResult(ERROR, "", config.driverValue("driver_merge_conflict_no_files_reason"))
		marked = markedPaths(cwd, paths)
	except (git.GitError, OSError) as error:
		return MergeResult(ERROR, "", f"{gitError}: {error}")
	if marked:
		return MergeResult(ERROR, "", f"{unresolved}: {', '.join(marked)}")
	try:
		runner(cwd, "--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul",
			stdin=commit_node.pathspecText(sorted(set(paths))))
		left = conflictedPaths(cwd, runner)
		if left:
			return MergeResult(ERROR, "", f"{unresolved}: {', '.join(left)}")
		git.refuseNewGitlinks(cwd, runner, ("HEAD", "MERGE_HEAD"))
		author = config.driverValue("driver_commit_author_name")
		email = config.driverValue("driver_commit_author_email")
		runner(cwd, "-c", f"user.name={author}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
			"commit", "--no-edit", "-q")
		if mergeInProgress(cwd, runner):
			return MergeResult(ERROR, "", f"{gitError}: merge still in progress after the commit")
		return MergeResult(MERGED, runner(cwd, "rev-parse", "HEAD").strip(), "")
	except git.GitError as error:
		return MergeResult(ERROR, "", f"{gitError}: {error}")


def makeMergeCompleteNode(runner=git.git):
	"""The merge-complete node: after the roles resolved the conflicts, finishes the merge (completeMerge) for the paths in
	the state key merge_conflicts. Writes merge_status (merged or error), merge_commit and message; an error is never a pass."""

	def node(state):
		paths = [one["path"] for one in state.get("merge_conflicts") or []]
		result = completeMerge(state["cwd"], paths, runner)
		return {"merge_commit": result.commit, "merge_status": result.status, "message": result.message}

	return node
