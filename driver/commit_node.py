"""The commit node of the driver: after the gates passed, it stages the change's explicit paths and makes one commit.

The pure decisions are here and need no git: which changed paths may be staged (secret-like files, the driver's and the
repo's out-of-scope paths and build directories named in home.json are never staged) and the commit message (the subject
comes from the state's run id, else a plain default; the last line is the attribution from home.json).
Every git call goes through an injected runner, runner(cwd, *args, stdin=None) -> stdout text, which raises
git.GitError on a failed command; the default is git.git. Outcomes: committed (the new commit's sha), nothing to commit
(a clean pass-through with its reason, never an error), and error (git failed: never a pass).
A nested repository is refused (git.refuseNested, git.refuseNewGitlinks); a gitlink HEAD already has may move.
Staging never uses `git add -A` or `git add .`: it adds the chosen paths only, after everything staged is unstaged.
A named node (commit_qa, commit_round) writes its identity as trailers (run, node, round), the same trailer keys the
developer's round commit uses; HEAD carrying that exact identity is the node's own commit and is never committed twice.
"""

from typing import NamedTuple

from driver import config, git, path_rules, role_guard

TESTS = "tests"  # the commit kinds of an implementation commit: the test paths, or the rest (ofKind)
IMPL = "impl"
COMMITTED = "committed"
NOTHING = "nothing"
ERROR = "error"


class CommitResult(NamedTuple):
	status: str
	commit: str  # the new commit's sha when committed, else ""
	message: str  # the reason when nothing was committed or git failed; "" when committed


def isExcluded(path):
	"""True when the driver never stages this changed path: the developer's PR description at the worktree root, a
	secret-like name, an out-of-scope path (the driver's own state and the repo's rules directory), or a path with an
	excluded directory name anywhere in it."""
	description = path == config.driverValue("driver_pr_description_file")
	secret = any(git.secretMatches(path, pattern) for pattern in config.driverValue("driver_secret_file_patterns"))
	scope = path_rules.matchesAny(path, config.driverValue("driver_out_of_scope_patterns"))
	excludedDirs = set(config.driverValue("driver_commit_excluded_dir_names"))
	inExcludedDir = any(part in excludedDirs for part in path.split("/")[:-1])
	return description or secret or scope or inExcludedDir


def splitPaths(paths):
	"""(paths to stage, paths left out), both sorted and without duplicates."""
	stage, skipped = [], []
	for path in sorted(set(paths)):
		(skipped if isExcluded(path) else stage).append(path)
	return stage, skipped


def statusPaths(text):
	"""Every path of `git status --porcelain=v1 -z --untracked-files=all` text: the new path and, for a rename or copy,
	the original path too (both leave the index or the tree in the commit)."""
	fields = text.split("\0")
	paths = []
	index = 0
	while index < len(fields):
		field = fields[index]
		index += 1
		if len(field) < 4:
			continue
		paths.append(field[3:])
		if field[0] in "RC" or field[1] in "RC":  # the next field is the original path
			if index < len(fields) and fields[index]:
				paths.append(fields[index])
			index += 1
	return paths


def identityPairs(run, node, failedRounds, mergeAttempt):
	"""The (trailer key, value) pairs that name one node's commit: the run, the node (in the role trailer) and the round
	(the failed-round count, with the merge attempt when there is one). Empty when the node is unnamed: an unnamed commit
	carries no identity and is never recognised as its own."""
	if not run or not node:
		return []
	keys = config.driverValue("driver_commit_trailer_keys")
	rnd = str(failedRounds or 0) + (f"-merge{mergeAttempt}" if mergeAttempt else "")
	return [(keys["run"], run), (keys["role"], node), (keys["round"], rnd)]


def ownCommit(cwd, pairs, runner=git.git):
	"""The sha of HEAD when HEAD's trailers carry exactly these pairs (the commit this node made before a stop), else None."""
	if not pairs:
		return None
	fields = "".join(f"%x1f%(trailers:key={key},valueonly,unfold)" for key, _ in pairs)
	output = runner(cwd, "log", "-1", f"--format=%H{fields}", "HEAD").strip()
	sha, *values = output.split("\x1f")
	values = [value.strip() for value in values]  # valueonly ends each value with a newline (git 2.43)
	return sha if values == [value for _, value in pairs] else None


def commitMessage(run, pairs=()):
	"""The subject from the run id (the plain default without one), a blank line, the identity trailers when there are any,
	then the attribution as the last line."""
	if run:
		subject = config.driverValue("driver_commit_script_subject").format(run=run)
	else:
		subject = config.driverValue("driver_commit_script_default_subject")
	trailers = [f"{key}: {value}" for key, value in pairs]
	return "\n".join([subject, "", *trailers, config.driverValue("driver_commit_attribution")]) + "\n"


def pathspecText(paths):
	return "".join(f"{path}\0" for path in paths)


def nothingMessage(skipped):
	reason = config.driverValue("driver_commit_nothing_reason")
	return f"{reason}: left out {', '.join(skipped)}" if skipped else reason


def testPathsOf(cwd, runner):
	"""The protected test paths of the guard file at the diff base: its tests and qaConfig entries (role_guard.readGuard).
	No guard file at the base means no test path; a guard that cannot be read raises ValueError."""
	guard = role_guard.readGuard(cwd, runner)
	return [] if guard is None else guard["tests"] + guard["qaConfig"]


def ofKind(kind, paths, testPaths):
	"""(paths of this kind, paths left out): a tests commit keeps the test paths, an impl commit the rest."""
	isTest = [role_guard.matchesAny(path, testPaths) for path in paths]
	if kind == TESTS:
		return [p for p, test in zip(paths, isTest) if test], [p for p, test in zip(paths, isTest) if not test]
	return [p for p, test in zip(paths, isTest) if not test], [p for p, test in zip(paths, isTest) if test]


def commitStaged(cwd, runner, run, pairs, originalIndex):
	"""Undo our own staging on rejection only if the hook left HEAD and the index intact."""
	head = runner(cwd, "rev-parse", "HEAD")
	staged = runner(cwd, "write-tree")
	try:
		author = config.driverValue("driver_commit_author_name")
		email = config.driverValue("driver_commit_author_email")
		runner(cwd, "-c", f"user.name={author}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
			"commit", "-q", "-F", "-", stdin=commitMessage(run, pairs))
	except git.GitError:
		if runner(cwd, "rev-parse", "HEAD") == head and runner(cwd, "write-tree") == staged:
			runner(cwd, "read-tree", originalIndex)
		raise


def runCommit(cwd, run, runner=git.git, node="", failedRounds=0, mergeAttempt=0, kind=None):
	"""Stages the change's safe paths and commits them; a CommitResult. Idempotent: a clean tree (the change is already
	committed) has nothing to stage, so no commit is made. When the node is named, its commit carries the identity trailers
	(run, node, round); a HEAD commit that carries this node's exact identity is its own commit from a run stopped before
	the checkpoint: it is returned as committed, and nothing is committed again."""
	try:
		pairs = identityPairs(run, node, failedRounds, mergeAttempt)
		own = ownCommit(cwd, pairs, runner)
		if own is not None:
			return CommitResult(COMMITTED, own, "")
		stage, skipped = splitPaths(statusPaths(runner(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all")))
		if kind:
			stage, left = ofKind(kind, stage, testPathsOf(cwd, runner))
			skipped = sorted(set(skipped + left))
		git.refuseNested(stage)
		if not stage:
			return CommitResult(NOTHING, "", nothingMessage(skipped))
		originalIndex = runner(cwd, "write-tree").strip()
		runner(cwd, "reset", "-q")  # unstage anything else, so the commit holds only the chosen paths
		runner(cwd, "--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul",
			stdin=pathspecText(stage))
		try:
			git.refuseNewGitlinks(cwd, runner)
		except git.GitError:
			runner(cwd, "read-tree", originalIndex)
			raise
		if not runner(cwd, "diff", "--cached", "--name-only", "-z").strip("\0"):
			return CommitResult(NOTHING, "", nothingMessage(skipped))
		commitStaged(cwd, runner, run, pairs, originalIndex)
		return CommitResult(COMMITTED, runner(cwd, "rev-parse", "HEAD").strip(), "")
	except (git.GitError, ValueError) as error:  # ValueError: a guard file that cannot be read (testPathsOf)
		return CommitResult(ERROR, "", f"{config.driverValue('driver_git_error_reason')}: {error}")


def makeCommitNode(runner=git.git, node="", kind=None):
	"""The commit node: returns the state update of runCommit. commit_status is committed, nothing or error; a commit
	that failed is never a pass (the caller routes on commit_status, not on the message).
	node: the graph's name for this commit node (commit_qa, commit_round); it goes into the commit's identity trailers.
	checked_head: a new commit made while the tests passed (state tests_passed is True) is the commit they ran on; a new
	commit without that, or an error, clears it to None; nothing to commit leaves it unchanged (no key in the update)."""

	def commitNode(state):
		result = runCommit(state["cwd"], state.get("run"), runner, node, state.get("failed_rounds") or 0,
			state.get("merge_attempt") or 0, kind)
		update = {"commit": result.commit, "commit_status": result.status,
			"message": result.message if result.status != COMMITTED else ""}
		if result.status == COMMITTED:
			update["checked_head"] = result.commit if state.get("tests_passed") is True else None
		elif result.status == ERROR:
			update["checked_head"] = None
		return update

	return commitNode
