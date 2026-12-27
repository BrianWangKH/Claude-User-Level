"""The limits of one role process: its filesystem sandbox and its environment (TMPDIR = the role's own temp directory).

executorLimits(cwd, command) is the production restrict of RoleRunner (adapter.py). Any failure raises: the topic cannot be
read, the temp directory is refused, the executor has no home directory in config, the selected sandbox is unavailable or a git dir
lies under a writable root. RoleRunner turns that into a not-ok role, so a role never runs unrestricted and never with
a shared temp directory.
"""

import contextlib
import copy
import json
import os
import pathlib
import tempfile
from collections import namedtuple

from driver import config, git, landlock, topic_tmp

# gitDirs: the git directories a native linter may read (lintLimits); no other process gets them this way.
RoleLimits = namedtuple("RoleLimits", "preexec env settings gitDirs", defaults=[None, ()])


class GitLayoutError(Exception):
	"""The worktree's git layout is not one the limits know (a linked worktree's git dir under <common>/worktrees/)."""


class ScopeError(Exception):
	"""A writable subdirectory (writeSubdirs) is not a path inside the worktree: refused before anything is made."""


def scopedDirs(cwd, subdirs):
	"""The worktree-relative subdirs, normalised, each created when missing. Refused (ScopeError) for an empty path, ".",
	an absolute path, a path with a .. segment, or one that resolves outside the worktree (a symlink included): the check
	runs before the directory is made, so nothing is created outside the worktree."""
	worktree = os.path.realpath(cwd)
	out = []
	for sub in subdirs:
		normal = os.path.normpath(sub) if sub else ""
		if (not normal or normal == "." or os.path.isabs(normal) or normal.startswith("..")
				or ".." in normal.split(os.sep)):
			raise ScopeError(f"writable subdirectory {sub!r} is not a path inside the worktree: refused")
		target = os.path.join(worktree, normal)
		if not _inside(os.path.realpath(target), worktree):
			raise ScopeError(f"writable subdirectory {sub!r} resolves outside the worktree: refused")
		os.makedirs(target, exist_ok=True)
		if not _inside(os.path.realpath(target), worktree):
			raise ScopeError(f"writable subdirectory {sub!r} resolves outside the worktree: refused")
		out.append(normal)
	return out


def _inside(path, root):
	return path.startswith(root.rstrip(os.sep) + os.sep)


def executorHome(executor):
	"""The executor home configured in driver_executor_home_dirs, before path expansion."""
	homes = config.driverValue("driver_executor_home_dirs")
	if executor not in homes:
		raise config.ConfigError(f"executor {executor!r} has no home directory in driver_executor_home_dirs")
	return homes[executor]


def executorPaths(executor):
	"""Select individual executor inputs and state. Never follow a redirected entry into another grant."""
	home = pathlib.Path(executorHome(executor)).expanduser()
	if home.is_symlink():
		raise ScopeError(f"symlinked executor home: {home}")
	read, write = [], []
	for key, paths in (("driver_executor_read_entries", read), ("driver_executor_state_dirs", write)):
		for entry in config.driverValue(key)[executor]:
			path = home / entry
			if not entry or entry in (".", "..") or os.path.basename(entry) != entry or path.is_symlink():
				raise ScopeError(f"invalid executor entry: {entry}")
			if paths is write:
				path.mkdir(mode=0o700, parents=True, exist_ok=True)
				topic_tmp.ownRealDir(path)
			if path.exists():
				paths.append(str(path))
	return read, write


def uvEnv(tmpDir):
	"""uv owns the cache. Only the installed wheels are shared across sandboxes."""
	target = pathlib.Path(tmpDir) / ".uv-cache"
	target.mkdir(mode=0o700, exist_ok=True)
	topic_tmp.ownRealDir(target)
	return {"TMPDIR": tmpDir, "UV_CACHE_DIR": str(target), **config.wheelsEnv()}


def goEnv(tmpDir):
	"""A role's own Go build cache over the person's, which it only reads (scripts/go-cache-layer.py)."""
	return {"GOCACHE": os.path.join(tmpDir, ".go-cache"), "GOCACHEPROG": config.gateSandbox()["env_set"]["GOCACHEPROG"]}


def forRole(limits, role):
	"""The native-sandbox limits narrowed to the role's own temp directory, uv cache and Go build cache. A role reads another
	role's directory only when driver_role_tmp_reads names it, and never writes it."""
	if "sandbox" not in (limits.settings or {}):
		return limits
	topicDir = limits.env["TMPDIR"]
	own = topic_tmp.ownTmpDir(role, topicDir)
	reads = [topic_tmp.ownTmpDir(other, topicDir) for other in config.driverValue("driver_role_tmp_reads").get(role, [])]
	settings = copy.deepcopy(limits.settings)
	filesystem = settings["sandbox"]["filesystem"]
	filesystem["allowRead"] = [own, *reads]
	filesystem["denyWrite"] += reads
	# Claude's Read tool checks working directories separately from the shell sandbox.
	directories = [own, *reads] if role == "verifier" else reads
	if directories:
		settings.setdefault("permissions", {})["additionalDirectories"] = directories
	return RoleLimits(limits.preexec, {**uvEnv(own), **goEnv(own), "CLAUDE_CODE_TMPDIR": own}, settings)


def commonDirOf(gitDir):
	"""The main repository's common git dir, from a linked worktree's git dir <main>/.git/worktrees/<name>: the parent
	of worktrees/. Any other layout (a main checkout's own git dir, anything unknown) is GitLayoutError."""
	parent = os.path.dirname(gitDir)
	if os.path.basename(parent) != "worktrees":
		raise GitLayoutError(f"git dir {gitDir} is not a linked worktree's <common>/worktrees/<name>: refusing")
	return os.path.dirname(parent)


def executorLimits(cwd, command, readOnly=False, writeSubdirs=None, tmpRoot=None):
	"""Claude creates its own command sandbox. Other executors retain the Landlock backend."""
	executor = os.path.basename(command)
	if executor != "claude":
		return roleLimits(cwd, executor, tmpRoot, readOnly, writeSubdirs)
	if readOnly and writeSubdirs is not None:
		raise ScopeError("conflicting worktree scopes")
	tmpDir = topic_tmp.ownTmpDir(topic_tmp.topicOf(cwd), tmpRoot)
	gitDir, commonDir = git.gitDirs(cwd)
	if commonDirOf(gitDir) != commonDir:
		raise GitLayoutError("inconsistent worktree git directories")
	denyWrite = [gitDir, commonDir, os.path.join(os.path.realpath(cwd), ".git")]
	settings = json.loads(config.driverValue("driver_claude_settings"))
	if readOnly or writeSubdirs is not None:
		denyWrite.append(os.path.realpath(cwd))
	if readOnly:
		settings["permissions"] = {"deny": ["Edit", "Write", "NotebookEdit"]}
	if writeSubdirs is not None:
		subdirs = scopedDirs(cwd, writeSubdirs)
		settings["permissions"] = {"allow": [f"Edit(./{sub}/**)" for sub in subdirs]}
	settings["sandbox"] = {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
		"filesystem": {"denyWrite": denyWrite, "denyRead": [os.path.dirname(tmpDir)], "allowRead": [tmpDir]}}
	return RoleLimits(None, uvEnv(tmpDir), settings)


def roleLimits(cwd, executor, tmpRoot=None, readOnly=False, writeSubdirs=None):
	"""RoleLimits for a role run in the worktree cwd by the executor named executor (the command name the adapter runs).

	tmpRoot overrides the shared temp root (tests only). The worktree's own git dir (what its .git file points to, as git
	resolves it) is read-only, read from the worktree's git state at run time, never from the main checkout's files. The
	main common git dir is read-only too when driver_landlock_read_common_git_dir is true: derived from the worktree's
	git dir and cross-checked against git's own answer; a mismatch is refused.

	readOnly: the whole worktree is read-only for the role (driver_read_only_roles). writeSubdirs (a list of worktree-
	relative paths, driver_write_subdirs_by_role): the worktree is read-only except those directories, which are made when
	missing; a path outside the worktree is ScopeError. Neither: the whole worktree is writable.
	"""
	if readOnly and writeSubdirs is not None:
		raise ScopeError("a read-only role cannot also have writable subdirectories: refused")
	topic = topic_tmp.topicOf(cwd)
	tmpDir = topic_tmp.ownTmpDir(topic, tmpRoot)
	gitDir, commonDir = git.gitDirs(cwd)
	if commonDirOf(gitDir) != commonDir:
		raise GitLayoutError(f"common git dir {commonDir} is not the one {gitDir} points to: refusing")
	subdirs = scopedDirs(cwd, writeSubdirs) if writeSubdirs is not None else []
	readGit = [gitDir]
	if config.driverValue("driver_landlock_read_common_git_dir"):
		readGit.append(commonDir)
	inputs, state = executorPaths(executor)
	options = {"extraWrite": state, "extraRead": [*readGit, *inputs],
		"writeCwd": not readOnly and writeSubdirs is None, "writeSubdirs": subdirs}
	preexec = landlock.restrictionFor(cwd, tmpDir, **options)
	return RoleLimits(preexec, uvEnv(tmpDir))


@contextlib.contextmanager
def gateLimits(cwd, limitsFor=None):
	"""A gate never inherits an executor home, session permissions or a role's writable cache: it gets its own directory. The
	limits of the code it starts are the gate sandbox's, which cannot be set up from inside a Landlock domain (Landlock
	refuses mounts), so there is no preexec."""
	if limitsFor is not None:
		yield limitsFor(cwd)
		return
	with tempfile.TemporaryDirectory(prefix="driver-gate-") as scratch:
		yield RoleLimits(None, uvEnv(scratch))


@contextlib.contextmanager
def lintLimits(cwd, limitsFor=None):
	"""gateLimits for the native linters, with the worktree's git directories. They come from git.gitDirs, which checks the
	worktree's .git pointer (a role can write it); lint-gate never follows the pointer itself. lint-gate starts every
	linter in the gate sandbox, under the Landlock rules of landlock_rules.py."""
	with gateLimits(cwd, limitsFor) as limits:
		yield limits if limitsFor is not None else limits._replace(gitDirs=tuple(git.gitDirs(cwd)))
