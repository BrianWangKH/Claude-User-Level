"""Git operations of the driver: the git dirs of a worktree, the base commit, the changes, the round commits.

A round commit is made by the driver after the developer role ends; the role process never commits. Its identity is
three git trailers at the end of the message (the keys come from home.json). The idempotency check reads the trailers,
never the subject, and only commits after the topic's base commit. The driver stages explicit paths only: the changes
are classified first (secret-like files and paths outside the developer's write scope are never staged).

The trust boundary. A role or a gate can write the worktree, its .git pointer included, so every git call of the driver
starts here (run; git and runTool are its forms) and every helper that calls git itself gets programEnv. Both hold these
rules before git starts:
- The .git pointer of a worktree the driver trusts (trustWorktree) is a plain file that names the git dir the main
  checkout registered when the worktree was added, and its target record has the text it had at creation. Neither value is
  read from the worktree: the first comes from the main checkout's .git, the second from the run's state.
- A populated gitlink of a linked worktree is a submodule whose git dir lies in the repository's own modules directory
  (requireOwnSubmodules): git enters a gitlink's repository and reads that repository's config.
- Settings that start a program and that the driver does not need are off (driver_git_settings, driver_git_options).
  Hooks run for the subcommands of driver_git_hook_commands only, and only from a directory no role can write.
What stays on comes from the config of the repository's git dir or the account, which no role can write: filters (git-lfs,
git-crypt), merge drivers, credential helpers, the ssh command, gpg.
A topic's base is baseCommit: merge-base of HEAD and topicTarget, the target the worktree recorded.
"""

import contextlib
import fnmatch
import json
import os
import pathlib
import subprocess
from typing import NamedTuple

from driver import config

GITLINK_MODE = "160000"  # the index mode of a commit of another repository (a submodule)
POINTER_PREFIX = "gitdir: "  # the one line of a .git file
HOOKS_SETTING = "core.hooksPath"
SHOWN_BYTES = 60  # of output that is not UTF-8: what an error shows on each side of the byte
NO_VALUE_EXIT = 1  # git config --get: the key is not set


class GitError(Exception):
	"""A git command failed."""


class Trust(NamedTuple):
	gitDir: str  # the git dir the main checkout registered for the worktree
	targetRecord: object  # the target record's text at creation, or None when the run does not know it


_trusted: dict = {}  # a worktree's resolved path -> its Trust, for this process
_exports: dict = {}  # the resolved path of a gate's export -> the checkout it was made from


def within(path, root):
	return path == root or path.startswith(root + os.sep)


def pointerTarget(directory):
	"""The path the .git file of directory names, or None when .git is not a plain file with one gitdir line."""
	pointer = os.path.join(directory, ".git")
	if os.path.islink(pointer) or not os.path.isfile(pointer):
		return None
	try:
		text = pathlib.Path(pointer).read_text(encoding="utf-8")
	except (OSError, ValueError):
		return None
	target = text.removeprefix(POINTER_PREFIX).rstrip("\n")
	if not text.startswith(POINTER_PREFIX) or not target or "\n" in target:
		return None
	return os.path.normpath(os.path.join(directory, target))


def registeredGitDir(mainDir, cwd):
	"""The git dir the main checkout registered for the worktree at cwd (git worktree add wrote it), or None. Read from the
	main checkout's .git only: no role can write there."""
	root = os.path.realpath(cwd)
	registry = os.path.join(os.path.realpath(mainDir), ".git", "worktrees")
	try:
		names = sorted(os.listdir(registry))
	except OSError:
		return None
	for name in names:
		try:
			pointer = pathlib.Path(registry, name, "gitdir").read_text(encoding="utf-8").strip()
		except (OSError, ValueError):
			continue
		if os.path.basename(pointer) == ".git" and os.path.realpath(os.path.dirname(pointer)) == root:
			return os.path.join(registry, name)
	return None


def readTargetRecord(cwd):
	"""The text of the worktree's target record, or None when it cannot be read."""
	try:
		return pathlib.Path(cwd, config.driverValue("driver_merge_origin_target_record")).read_text(encoding="utf-8")
	except (OSError, ValueError):
		return None


def trustWorktree(mainDir, cwd, targetRecord=None):
	"""From now on every git call of this process on cwd is held to the main checkout's registration and, when given, to
	the target record's text at creation. Returns False (nothing is held) when cwd is not a registered worktree of mainDir."""
	gitDir = registeredGitDir(mainDir, cwd)
	if gitDir is None:
		return False
	_trusted[os.path.realpath(cwd)] = Trust(gitDir, targetRecord)
	return True


def trustByLayout(cwd):
	"""trustWorktree for a command that was given only the worktree. The pointer names the main checkout, so the answer is
	checked against what no role can write: the main checkout stands beside the directory of worktrees (where
	create_worktree puts them) and has registered this worktree. Anything else is a GitError, before git runs."""
	root = os.path.realpath(cwd)
	target = pointerTarget(root)
	mainDir = str(pathlib.Path(target).parents[2]) if target else ""
	beside = os.path.dirname(mainDir) == os.path.dirname(os.path.dirname(root))
	if not target or not beside or not trustWorktree(mainDir, root):
		raise GitError(config.driverValue("driver_git_pointer_reason"))
	requireTrusted(root)


def requireTrusted(path):
	"""Raises GitError when path lies in a trusted worktree whose pointer or target record is not the trusted one."""
	real = os.path.realpath(path)
	for root, trust in list(_trusted.items()):
		if not within(real, root):
			continue
		target = pointerTarget(root)
		if target is None or within(target, root) or os.path.realpath(target) != trust.gitDir:
			raise GitError(config.driverValue("driver_git_pointer_reason"))
		if trust.targetRecord is not None and readTargetRecord(root) != trust.targetRecord:
			raise GitError(config.driverValue("driver_target_record_changed_reason"))


def isLinked(cwd):
	"""True when cwd is the root of a linked worktree: trusted as one, or its .git is a file."""
	return os.path.realpath(cwd) in _trusted or os.path.isfile(os.path.join(cwd, ".git"))


def _settingArgs(settings):
	return [arg for key, value in settings.items() for arg in ("-c", f"{key}={value}")]


def _plain(cwd, *args):
	"""A read this module needs for its own checks: every program setting off, no check of its own."""
	return subprocess.run(["git", "-C", cwd, *_settingArgs(config.driverValue("driver_git_settings")), *args],
		capture_output=True, text=True, errors="surrogateescape", check=False)


def _gitlinksOf(cwd):
	"""The paths of the index entries of cwd that are commits of another repository; none when git cannot read the index: no
	git command enters a gitlink without reading it, so the caller's own command fails and gives its own reason."""
	done = _plain(cwd, "ls-files", "-s", "-z")
	if done.returncode != 0:
		return []
	return sorted({entry.partition("\t")[2] for entry in done.stdout.split("\0") if entry.startswith(GITLINK_MODE + " ")})


def _requireOwnRepository(root, path, modules):
	"""The repository at the gitlink path of root is a submodule of this repository, not one a role put there."""
	directory = os.path.join(root, path)
	if not os.path.lexists(os.path.join(directory, ".git")):
		return  # not populated: git has no repository to enter
	target = pointerTarget(directory)
	real = os.path.realpath(target) if target else ""
	if os.path.realpath(directory) != directory or not any(within(real, own) for own in modules):
		raise GitError(f"{config.driverValue('driver_nested_repository_reason')}: {path}")
	for inner in _gitlinksOf(directory):
		_requireOwnRepository(directory, inner, modules)


def requireOwnSubmodules(cwd):
	"""Raises GitError when a gitlink of the linked worktree at cwd holds a repository that is not a submodule of its own
	repository. A main checkout is not checked: no role writes there."""
	root = os.path.realpath(cwd)
	if not isLinked(root):
		return
	links = _gitlinksOf(root)
	if not links:
		return
	lines = _plain(root, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").stdout.splitlines()
	modules = [os.path.join(os.path.realpath(line), "modules") for line in lines]
	for path in links:
		_requireOwnRepository(root, path, modules)


def _splitArgs(cwd, args):
	"""(the directory git works in, the arguments before the subcommand, the subcommand and its arguments)."""
	at = 0
	while at < len(args) and args[at].startswith("-"):
		if args[at] == "-C":
			cwd = os.path.join(cwd, args[at + 1])
		at += 2 if args[at] in ("-C", "-c") else 1
	return cwd, list(args[:at]), list(args[at:])


def _hooksAreTheOwners(cwd):
	"""Whether the repository's hooks directory is one no role can write: the git dir's own, or an absolute core.hooksPath
	that lies in no linked worktree. A relative one names a directory of the worktree itself."""
	# The setting is read without this module's own value for it.
	settings = {key: value for key, value in config.driverValue("driver_git_settings").items() if key != HOOKS_SETTING}
	done = subprocess.run(["git", "-C", cwd, *_settingArgs(settings), "config", "--type=path", "--get", HOOKS_SETTING],
		capture_output=True, text=True, errors="surrogateescape", check=False)
	path = done.stdout.rstrip("\n")
	return done.returncode == NO_VALUE_EXIT or (os.path.isabs(path) and not _inLinkedWorktree(os.path.realpath(path)))


def _inLinkedWorktree(path):
	places = [path, *map(str, pathlib.Path(path).parents)]
	return any(place in _trusted or os.path.isfile(os.path.join(place, ".git")) for place in places)


def argvOf(cwd, args):
	"""The arguments of one git call: the program settings off, and the subcommand's own options against programs."""
	where, before, rest = _splitArgs(cwd, args)
	command = rest[0] if rest else ""
	settings = config.driverValue("driver_git_settings")
	if command in config.driverValue("driver_git_hook_commands") and _hooksAreTheOwners(where):
		del settings[HOOKS_SETTING]
	options = config.driverValue("driver_git_options").get(command, [])
	return ["-C", cwd, "--no-pager", *_settingArgs(settings), *before, *rest[:1], *options, *rest[1:]]


def run(cwd, *args, env=None, **options):
	"""One git call of the driver, whatever its exit code: the CompletedProcess (bytes unless options ask for text). A
	worktree that breaks a rule of the trust boundary is a GitError and git does not start on it."""
	cwd = str(cwd)
	where = _splitArgs(cwd, args)[0]
	requireTrusted(where)
	requireOwnSubmodules(where)
	fullEnv = None if env is None else {**os.environ, **env}
	return subprocess.run(["git", *argvOf(cwd, args)], capture_output=True, check=False, env=fullEnv, **options)


def programEnv(*places):
	"""The environment additions for a program that runs git itself on places (paths): the same settings, after the same
	checks. A setting already in GIT_CONFIG_COUNT stays; ours come after it and win."""
	for place in places:
		requireTrusted(place)
		if os.path.isdir(place):
			requireOwnSubmodules(place)
	given = os.environ.get("GIT_CONFIG_COUNT", "")
	first = int(given) if given.isdecimal() else 0
	settings = config.driverValue("driver_git_settings")
	values = {"GIT_CONFIG_COUNT": str(first + len(settings))}
	for number, (key, value) in enumerate(settings.items(), first):
		values[f"GIT_CONFIG_KEY_{number}"] = key
		values[f"GIT_CONFIG_VALUE_{number}"] = value
	return values


def git(cwd, *args, stdin=None, env=None):
	"""The stdout of one git call as text, every byte as git wrote it: a text pipe would turn the "\\r" of a file name into
	"\\n", and the path would then name no file. GitError when the call fails, and when its output is not UTF-8: a path that
	is not text cannot go through the run's state (the checkpoint stores it with "?" and it names another file)."""
	done = run(cwd, *args, env=env, input=None if stdin is None else stdin.encode("utf-8"))
	call = f"git {' '.join(args)}".encode("utf-8", "backslashreplace").decode("utf-8")
	if done.returncode != 0:
		raise GitError(f"{call} failed in {cwd}: {done.stderr.decode('utf-8', 'backslashreplace').strip()}")
	try:
		return done.stdout.decode("utf-8")
	except UnicodeDecodeError as error:
		near = error.object[max(0, error.start - SHOWN_BYTES):error.end + SHOWN_BYTES].replace(b"\0", b" ")
		shown = near.decode("utf-8", "backslashreplace").strip()
		raise GitError(f"{call} in {cwd}: a file name or text is not UTF-8, near \"{shown}\"") from error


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
			errors="replace", check=False, env={**os.environ, **programEnv(cwd)})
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
	"""argv run from cwd: (return code, stdout, stderr). A program that cannot start is a GitError. git goes through run;
	any other program may call git itself on cwd or on a directory in argv, so it gets programEnv of those."""
	reading = {"text": True, "encoding": "utf-8", "errors": "replace"}
	try:
		if argv[0] == "git":
			done = run(cwd, *argv[1:], **reading)
		else:
			places = [cwd, *(arg for arg in argv[1:] if os.path.isabs(arg))]
			# nosemgrep: dangerous-subprocess-use-audit — callers build Git argv; subprocess.run uses shell=False.
			done = subprocess.run(list(argv), cwd=cwd, capture_output=True, check=False,
				env={**os.environ, **programEnv(*places)}, **reading)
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
		done = run(cwd, *args, text=True, encoding="utf-8", errors="replace", timeout=timeout)
	except subprocess.TimeoutExpired:
		return False, f"timeout after {timeout}s"
	except (GitError, OSError, subprocess.SubprocessError) as error:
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


@contextlib.contextmanager
def exportOf(export, checkout):
	"""For the block, export (tested_content.py) stands for checkout when a gate asks for the topic's target: the export's
	.git is a file like a linked worktree's, whatever checkout is, and only checkout's own record is the trusted one."""
	real = os.path.realpath(export)
	_exports[real] = str(checkout)
	try:
		yield
	finally:
		del _exports[real]


def topicTarget(cwd, baseRef=None):
	"""The ref the topic at cwd was cut from and merges into: baseRef when the caller names one, else the target the linked
	worktree recorded at creation. An unreadable record is a GitError, never another branch. Only a checkout that is not a
	linked worktree, which has no record, uses driver_base_ref. An export answers as the checkout it was made from."""
	if baseRef is not None:
		return baseRef
	cwd = _exports.get(os.path.realpath(cwd), cwd)
	if not isLinked(cwd):
		return config.driverValue("driver_base_ref")
	target = targetBranchOf(cwd, os.path.realpath(cwd))
	if not target:
		raise GitError(f"{config.driverValue('driver_target_unreadable_reason')}: {cwd}")
	return target


def baseCommit(cwd, target=None, runner=None):
	"""The commit the topic was cut from: merge-base of HEAD and topicTarget. Every base of the driver comes from here."""
	return (runner or git)(cwd, "merge-base", "HEAD", topicTarget(cwd, target)).strip()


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

	The base is baseCommit's (baseRef: the ref the caller names, if any).
	Raises GuardUnreadable for a missing file, invalid JSON, a non-object, or a guarded key that is not a list of
	patterns: a guard that cannot be read protects nothing the driver can check, so the round stops.
	"""
	base = baseCommit(cwd, baseRef)
	guardFile = config.driverValue("driver_guard_paths_file")
	done = run(cwd, "show", f"{base}:{guardFile}")
	if done.returncode != 0:
		raise GuardUnreadable(f"{guardFile} is not in the base commit {base}")
	try:
		guard = json.loads(done.stdout.decode("utf-8"))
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


def secretMatches(path, pattern):
	"""A secret pattern matches the relative path, the same pattern under any directory (so secrets/** holds at any
	depth), or the base name."""
	return (fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, "*/" + pattern)
		or fnmatch.fnmatchcase(os.path.basename(path), pattern))


def classify(cwd, changes, baseRef=None):
	"""Split the changed paths into safe (may be staged), secret (secret-like file names) and outOfScope.

	The guard is read at baseCommit (baseRef: the ref the caller names, if any)."""
	# Imported here, not at the top: the opencode sandbox runs this module without scripts/.
	from driver import path_rules
	secretPatterns = config.driverValue("driver_secret_file_patterns")
	scopePatterns = config.driverValue("driver_out_of_scope_patterns") + readGuard(cwd, baseRef)
	result = {"safe": [], "secret": [], "outOfScope": []}
	for change in changes:
		path = change["path"]
		if any(secretMatches(path, pattern) for pattern in secretPatterns):
			result["secret"].append(path)
		elif path_rules.matchesAny(path, scopePatterns):
			result["outOfScope"].append(path)
		else:
			result["safe"].append(path)
	return result


def nestedRepositories(cwd, runner=git):
	"""The directories of the worktree that hold a repository of their own, among the parents of every tracked and
	untracked file. A gitlink of the index is a file here, so a submodule is not one. An ignored directory is not looked
	into: git never enters it and cannot add it."""
	names = runner(cwd, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
	directories = {str(parent) for name in names for parent in pathlib.PurePosixPath(name + "x").parents}
	return sorted(one for one in directories - {"."} if os.path.lexists(os.path.join(cwd, one, ".git")))


def refuseNested(paths):
	"""Raises GitError for a path git names with a trailing "/": an untracked repository, which add turns into a gitlink."""
	nested = [path for path in paths if path.endswith("/")]
	if nested:
		raise GitError(f"{config.driverValue('driver_nested_repository_reason')}: {', '.join(nested)}")


def newGitlinks(cwd, runner=git, head="HEAD"):
	"""The paths that are a gitlink in the index and not in head."""
	fields = runner(cwd, "diff", "--cached", "--raw", "-z", "--no-renames", "--ignore-submodules=none", head).split("\0")
	modes = [entry.split()[:2] for entry in fields[:-1:2]]
	return {path for (old, new), path in zip(modes, fields[1::2]) if new == GITLINK_MODE and old != ":" + GITLINK_MODE}


def refuseNewGitlinks(cwd, runner=git, heads=("HEAD",)):
	"""Raises GitError when the index has a gitlink that none of heads has (a merge has two)."""
	new = sorted(set.intersection(*(newGitlinks(cwd, runner, head) for head in heads)))
	if new:
		raise GitError(f"{config.driverValue('driver_nested_repository_reason')}: {', '.join(new)}")


def commitPaths(cwd, identity, paths):
	"""Commit exactly the given paths with the round's identity; returns the new commit's sha.

	Anything else staged is unstaged first, so the commit holds only the given paths. A nested repository is refused.
	"""
	refuseNested(paths)
	git(cwd, "reset", "-q")
	pathspec = "".join(f"{path}\0" for path in paths)
	git(cwd, "add", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=pathspec,
		env={"GIT_LITERAL_PATHSPECS": "1"})
	refuseNewGitlinks(cwd)
	author = config.driverValue("driver_commit_author_name")
	email = config.driverValue("driver_commit_author_email")
	git(cwd, "-c", f"user.name={author}", "-c", f"user.email={email}", "-c", "commit.gpgsign=false",
		"commit", "-q", "-F", "-", stdin=commitMessage(identity))
	return git(cwd, "rev-parse", "HEAD").strip()
