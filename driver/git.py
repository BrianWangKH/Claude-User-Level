"""Git operations of the driver: the git dirs of a worktree, the base commit, the changes, the round commits.

A round commit is made by the driver after the developer role ends; the role process never commits. Its identity is
three git trailers at the end of the message (the keys come from home.json). The idempotency check reads the trailers,
never the subject, and only commits after the topic's base commit. The driver stages explicit paths only: the changes
are classified first (secret-like files and paths outside the developer's write scope are never staged).
"""

import fnmatch
import json
import os
import pathlib
import subprocess

from driver import config


class GitError(Exception):
	"""A git command failed."""


def git(cwd, *args, stdin=None, env=None):
	fullEnv = None
	if env is not None:
		fullEnv = {**os.environ, **env}
	done = subprocess.run(["git", "-C", cwd, *args], input=stdin, capture_output=True, text=True, check=False,
		env=fullEnv)
	if done.returncode != 0:
		raise GitError(f"git {' '.join(args)} failed in {cwd}: {done.stderr.strip()}")
	return done.stdout


def gitDirs(cwd):
	"""(git dir, common git dir) of the worktree at cwd, absolute and resolved."""
	lines = git(cwd, "rev-parse", "--git-dir", "--git-common-dir").splitlines()
	return tuple(os.path.realpath(os.path.join(cwd, line)) for line in lines[:2])


def flowModeOf(cwd):
	"""The flow mode of the checkout at cwd, read with config/homeconfig.py flow-mode (the reader the sh scripts use). A
	failed read is a GitError: the caller stops and never guesses a mode."""
	script = os.path.join(str(config.CONFIG_DIR), "homeconfig.py")
	program = config.driverValue("driver_flow_mode_python")
	try:
		# nosemgrep: dangerous-subprocess-use-audit — fixed helper path and argv are executed directly, without a shell.
		done = subprocess.run([program, script, "flow-mode", cwd], capture_output=True, text=True, encoding="utf-8",
			errors="replace", check=False)
	except (OSError, subprocess.SubprocessError) as error:
		raise GitError(f"flow mode of {cwd}: cannot run {script}: {error}")
	if done.returncode != 0:
		raise GitError(f"flow mode of {cwd}: {done.stderr.strip() or f'exit {done.returncode}'}")
	return done.stdout.strip()


def commonDirOf(cwd):
	"""(git dir, common git dir) of the repository at cwd, both absolute and resolved; a GitError when cwd is not in one.
	A linked worktree's git dir differs from its common dir; the main checkout's are equal."""
	code, gitDir, _ = runTool(cwd, "git", "rev-parse", "--absolute-git-dir")
	codeCommon, common, _ = runTool(cwd, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")
	if code != 0 or codeCommon != 0:
		raise GitError(f"not inside a git repo: {cwd}")
	return os.path.realpath(gitDir.strip()), os.path.realpath(common.strip())


def srcFile(key):
	"""The file named by config value key, relative to the home root."""
	return os.path.join(str(pathlib.Path(config.CONFIG_DIR).parent), config.driverValue(key))


def runTool(cwd, *argv):
	"""argv run from cwd: (return code, stdout, stderr). A program that cannot start is a GitError."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — callers build Git argv; subprocess.run uses shell=False.
		done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
			check=False)
	except (OSError, subprocess.SubprocessError) as error:
		raise GitError(f"cannot run {argv[0]}: {error}")
	return done.returncode, done.stdout, done.stderr


def homeconfig(cwd, *args):
	"""config/homeconfig.py <args>, run from cwd (the python of driver_flow_mode_python): its stdout. A failed run is a
	GitError carrying its stderr."""
	script = os.path.join(str(config.CONFIG_DIR), "homeconfig.py")
	code, out, err = runTool(cwd, config.driverValue("driver_flow_mode_python"), script, *args)
	if code != 0:
		raise GitError(err.strip() or f"homeconfig {' '.join(args)}: exit {code}")
	return out


def fetchDetail(stderr, code):
	"""One line of git's message: its fatal: or error: line, else its first line, else the exit code."""
	lines = [line.strip() for line in stderr.splitlines() if line.strip()]
	important = [line for line in lines if line.startswith(("fatal:", "error:"))]
	return (important or lines or [f"exit {code}"])[0]


def defaultFetch(cwd):
	"""`git fetch --quiet origin` in cwd, killed after driver_fetch_origin_timeout_seconds: (True, "") on success, else
	(False, one-line detail); a timeout is a failure too."""
	args = config.driverValue("driver_fetch_origin_args")
	timeout = config.driverValue("driver_fetch_origin_timeout_seconds")
	try:
		done = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, encoding="utf-8",
			errors="replace", timeout=timeout, check=False)
	except subprocess.TimeoutExpired:
		return False, f"timeout after {timeout}s"
	except (OSError, subprocess.SubprocessError) as error:
		return False, str(error)
	if done.returncode == 0:
		return True, ""
	return False, fetchDetail(done.stderr, done.returncode)


def fetchBeforeWork(cwd, fetch=None, flowMode=None):
	"""The fetch a node runs before its work, unless the checkout at cwd is in local mode (the local target is the source of
	truth: nothing runs). Returns None when the work may go on, else the failure message: driver_fetch_failed_reason, then
	git's detail."""
	if (flowMode or flowModeOf)(cwd) == config.driverValue("driver_fetch_origin_local_mode"):
		return None
	ok, detail = (fetch or defaultFetch)(cwd)
	if ok:
		return None
	return f"{config.driverValue('driver_fetch_failed_reason')}: {detail}"


def worktreeFor(cwd, target):
	"""(path, branch) of the worktree whose branch is target (or ends with /target); the last match wins. ("", "") when none."""
	path, branch, current = "", "", ""
	for line in git(cwd, "worktree", "list", "--porcelain").splitlines():
		if line.startswith("worktree "):
			current = line[len("worktree "):]
		elif line.startswith("branch refs/heads/"):
			candidate = line[len("branch refs/heads/"):]
			if candidate == target or candidate.rsplit("/", 1)[-1] == target:
				path, branch = current, candidate
	return path, branch


def isAncestor(cwd, ancestor, descendant):
	"""True when ancestor is contained in descendant (git merge-base --is-ancestor); any failure is False."""
	code, _, _ = runTool(cwd, "git", "merge-base", "--is-ancestor", ancestor, descendant)
	return code == 0


def targetBranchOf(cwd, worktree):
	"""The worktree's target branch (base-ref.sh, in its flow mode), or None when base-ref.sh fails."""
	code, out, _ = runTool(cwd, "bash", srcFile("driver_worktree_base_ref_script"), worktree)
	return out.strip() if code == 0 else None


def _pointerBytes(cwd):
	pointer = os.path.join(cwd, ".git")
	if os.path.isfile(pointer):
		with open(pointer, "rb") as handle:
			return handle.read()
	if os.path.isdir(pointer):
		return b"<dir>"
	return None


def pointerSnapshot(cwd):
	"""The bytes of the worktree's .git pointer and its git dirs, to compare before and after a role."""
	return {"pointer": _pointerBytes(cwd), "gitDirs": gitDirs(cwd)}


def pointerChanged(before, cwd):
	"""True when the .git pointer's bytes differ, or its git dirs differ or cannot be read any more."""
	if _pointerBytes(cwd) != before["pointer"]:
		return True
	try:
		return gitDirs(cwd) != before["gitDirs"]
	except GitError:
		return True


def baseCommit(cwd, target=None):
	"""The commit the topic was cut from: merge-base of HEAD and the target branch."""
	target = target if target is not None else config.driverValue("driver_base_ref")
	return git(cwd, "merge-base", "HEAD", target).strip()


def commitMessage(identity):
	keys = config.driverValue("driver_commit_trailer_keys")
	subject = config.driverValue("driver_commit_subject").format(
		role=identity["role"], round=identity["round"], run=identity["run"])
	trailers = [
		f"{keys['run']}: {identity['run']}",
		f"{keys['role']}: {identity['role']}",
		f"{keys['round']}: {identity['round']}",
	]
	return "\n".join([subject, "", *trailers]) + "\n"


def roundCommits(cwd, base):
	"""Each commit after base (all of HEAD's history when base is None) with its trailers."""
	keys = config.driverValue("driver_commit_trailer_keys")
	fields = ["%H"] + [f"%(trailers:key={keys[name]},valueonly,unfold)" for name in ("run", "role", "round")]
	fmt = "%x1f".join(fields) + "%x1e"
	revision = f"{base}..HEAD" if base is not None else "HEAD"
	output = git(cwd, "log", revision, f"--format={fmt}")
	records = []
	for record in output.split("\x1e"):
		if not record.strip():
			continue
		sha, run, role, rnd = (part.strip() for part in record.strip("\n").split("\x1f"))
		records.append({"sha": sha, "run": run, "role": role, "round": rnd})
	return records


def findRoundCommit(cwd, identity, base):
	"""The commit after base that carries this identity in its trailers, or None."""
	wanted = {"run": identity["run"], "role": identity["role"], "round": str(identity["round"])}
	for record in roundCommits(cwd, base):
		if {key: record[key] for key in wanted} == wanted:
			return record
	return None


def changedFiles(cwd):
	"""Every changed path: modified, added, untracked (all files, not only directories), deleted, renamed.

	Each entry is {"path", "status"}; status is the git letter (M, A, D, R, ?). A rename lists its new and old path.
	"""
	output = git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all")
	fields = output.split("\0")
	changes = []
	index = 0
	while index < len(fields):
		field = fields[index]
		index += 1
		if len(field) < 4:
			continue
		x, y, path = field[0], field[1], field[3:]
		if x + y == "??":
			status = "?"
		else:
			status = x if x != " " else y
		changes.append({"path": path, "status": status})
		if x in "RC" or y in "RC":  # the next field is the original path
			original = fields[index] if index < len(fields) else ""
			index += 1
			if original:
				changes.append({"path": original, "status": "R"})
	return changes


class GuardUnreadable(Exception):
	"""The guard file cannot be read from the base commit, or is not a valid guard."""


def readGuard(cwd, baseRef=None):
	"""The protected patterns of the guard file as committed at the base commit (never HEAD, never the worktree).

	The base is merge-base(HEAD, baseRef) for the baseRef the caller passes (home.json's driver_base_ref when none).
	Raises GuardUnreadable for a missing file, invalid JSON, a non-object, or a guarded key that is not a list of
	patterns: a guard that cannot be read protects nothing the driver can check, so the round stops.
	"""
	base = baseCommit(cwd, baseRef)
	guardFile = config.driverValue("driver_guard_paths_file")
	done = subprocess.run(["git", "-C", cwd, "show", f"{base}:{guardFile}"], capture_output=True, text=True,
		check=False)
	if done.returncode != 0:
		raise GuardUnreadable(f"{guardFile} is not in the base commit {base}")
	try:
		guard = json.loads(done.stdout)
	except ValueError as error:
		raise GuardUnreadable(f"{guardFile} is not valid JSON: {error}") from error
	if not isinstance(guard, dict):
		raise GuardUnreadable(f"{guardFile} is not a JSON object")
	patterns = []
	for key in config.driverValue("driver_guard_path_keys"):
		value = guard.get(key)
		if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
			raise GuardUnreadable(f"{guardFile}: key {key!r} is missing or is not a list of patterns")
		patterns.extend(value)
	return patterns


def pathMatches(path, pattern):
	"""A pattern ending in / names a directory (every path below it); any other pattern names a path."""
	if pattern.endswith("/"):
		return fnmatch.fnmatchcase(path, pattern + "*")
	return fnmatch.fnmatchcase(path, pattern)


def secretMatches(path, pattern):
	"""A secret pattern matches the relative path, the same pattern under any directory (so secrets/** holds at any
	depth), or the base name."""
	return (fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, "*/" + pattern)
		or fnmatch.fnmatchcase(os.path.basename(path), pattern))


def classify(cwd, changes, baseRef=None):
	"""Split the changed paths into safe (may be staged), secret (secret-like file names) and outOfScope.

	The guard is read from the base of baseRef (the caller's; home.json's driver_base_ref when None)."""
	secretPatterns = config.driverValue("driver_secret_file_patterns")
	scopePatterns = config.driverValue("driver_out_of_scope_patterns") + readGuard(cwd, baseRef)
	result = {"safe": [], "secret": [], "outOfScope": []}
	for change in changes:
		path = change["path"]
		if any(secretMatches(path, pattern) for pattern in secretPatterns):
			result["secret"].append(path)
		elif any(pathMatches(path, pattern) for pattern in scopePatterns):
			result["outOfScope"].append(path)
		else:
			result["safe"].append(path)
	return result


def commitPaths(cwd, identity, paths):
	"""Commit exactly the given paths with the round's identity; returns the new commit's sha.

	Anything else staged is unstaged first, so the commit holds only the given paths.
	"""
	git(cwd, "reset", "-q")
	pathspec = "".join(f"{path}\0" for path in paths)
	git(cwd, "add", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=pathspec,
		env={"GIT_LITERAL_PATHSPECS": "1"})
	author = config.driverValue("driver_commit_author_name")
	email = config.driverValue("driver_commit_author_email")
	git(cwd, "-c", f"user.name={author}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
		"commit", "-q", "-F", "-", stdin=commitMessage(identity))
	return git(cwd, "rev-parse", "HEAD").strip()
