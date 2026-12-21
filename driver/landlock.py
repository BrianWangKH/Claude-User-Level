"""Landlock: a kernel rule that limits what a process may read and write, for any CLI and without its cooperation.

A role process (the claude the adapter starts) gets two lists of roots. Write roots get write, read and execute rights
under them; read roots get read and execute rights only. Every other path is denied for read, write and execute.
The driver grants the role its scoped checkout, topic scratch space and selected session state. Shared tools and
caches are read-only. Git metadata is never writable. ABI 3 is required to mediate file truncation.
The kernel ABI constants below are fixed by the Linux uapi header <linux/landlock.h>; the paths are not.
"""

import ctypes
import functools
import os
import stat

from driver import config, git

SYS_LANDLOCK_CREATE_RULESET = 444  # x86_64 syscall numbers
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
CREATE_RULESET_VERSION = 1 << 0
RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38
# Filesystem access rights of the uapi (ABI 3 or later).
ACCESS_EXECUTE = 1 << 0
ACCESS_READ_FILE = 1 << 2
ACCESS_READ_DIR = 1 << 3
ACCESS_TRUNCATE = 1 << 14
ACCESS_WRITE = (
	(1 << 1)   # WRITE_FILE
	| (1 << 4)  # REMOVE_DIR
	| (1 << 5)  # REMOVE_FILE
	| (1 << 6)  # MAKE_CHAR
	| (1 << 7)  # MAKE_DIR
	| (1 << 8)  # MAKE_REG
	| (1 << 9)  # MAKE_SOCK
	| (1 << 10)  # MAKE_FIFO
	| (1 << 11)  # MAKE_BLOCK
	| (1 << 12)  # MAKE_SYM
	| (1 << 13)  # REFER: rename between writable directories (tool environment creation)
	| ACCESS_TRUNCATE
)
ACCESS_READ = ACCESS_READ_FILE | ACCESS_READ_DIR | ACCESS_EXECUTE
ACCESS_HANDLED = ACCESS_WRITE | ACCESS_READ  # everything not granted by a rule is denied
ACCESS_FILE_ONLY = ACCESS_READ_FILE | ACCESS_EXECUTE | (1 << 1) | ACCESS_TRUNCATE  # the rights a rule on a plain file may carry

_libc = ctypes.CDLL(None, use_errno=True)


class LandlockUnavailable(Exception):
	"""The kernel has no Landlock."""


class GitDirWritable(Exception):
	"""A git dir lies under a writable root: the limit could not keep a role from writing it."""


class RulesetAttr(ctypes.Structure):
	_fields_ = [("handled_access_fs", ctypes.c_uint64)]


class PathBeneathAttr(ctypes.Structure):
	_pack_ = 1
	_fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _syscall(number, *args):
	result = _libc.syscall(ctypes.c_long(number), *args)
	if result < 0:
		error = ctypes.get_errno()
		raise OSError(error, os.strerror(error))
	return result


def abiVersion():
	"""The Landlock ABI version, or 0 when the kernel has none."""
	try:
		return _syscall(SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))
	except OSError:
		return 0


def available():
	return abiVersion() >= 3


def _addRule(rulesetFd, path, access):
	"""Grants access under path. A plain file gets only the file rights (the kernel refuses directory rights on it)."""
	parentFd = os.open(path, os.O_PATH | os.O_CLOEXEC)
	try:
		if not stat.S_ISDIR(os.fstat(parentFd).st_mode):
			access &= ACCESS_FILE_ONLY
		rule = PathBeneathAttr(access, parentFd)
		_syscall(SYS_LANDLOCK_ADD_RULE, ctypes.c_int(rulesetFd), ctypes.c_int(RULE_PATH_BENEATH),
			ctypes.byref(rule), ctypes.c_uint32(0))
	finally:
		os.close(parentFd)


def restrictProcess(writablePaths, readablePaths):
	"""Runs in the child before exec: write, read and execute under writablePaths; read and execute under
	readablePaths; everything else denied. Raises OSError when the kernel refuses (the child then never execs)."""
	attr = RulesetAttr(ACCESS_HANDLED)
	rulesetFd = _syscall(SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)),
		ctypes.c_uint32(0))
	try:
		for path in writablePaths:
			_addRule(rulesetFd, path, ACCESS_WRITE | ACCESS_READ)
		for path in readablePaths:
			_addRule(rulesetFd, path, ACCESS_READ)
		if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
			error = ctypes.get_errno()
			raise OSError(error, os.strerror(error))
		_syscall(SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(rulesetFd), ctypes.c_uint32(0))
	finally:
		os.close(rulesetFd)


def _within(path, root):
	return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _unique(paths):
	seen = []
	for path in paths:
		if path not in seen:
			seen.append(path)
	return seen


def ensureFiles(paths):
	"""Creates each missing file in paths, empty. A file that exists (even a broken link) is never touched. A failure
	raises: the caller then starts nothing."""
	for path in paths:
		expanded = os.path.expanduser(path)
		if not os.path.lexists(expanded):
			with open(expanded, "x", encoding="utf-8"):
				pass


def rootsFor(cwd, tmpDir, extraWrite, readPaths, writeFiles=(), writeCwd=True, writeSubdirs=()):
	"""(writable, readable) roots of a role run in the worktree cwd with its own temp dir tmpDir. Pure: no git, no kernel.

	Writable: cwd (only when writeCwd: a read-only role has the worktree as a read root), tmpDir, the configured extra write
	paths and the single files writeFiles (a file grants its own rights only, never its directory's). writeSubdirs (only
	with writeCwd False): worktree-relative directories the role may write, each resolved and required to lie inside the
	worktree (ConfigError otherwise). Readable: the configured read paths plus every writable root, and cwd itself. A
	configured path that does not exist is skipped: skipping one only withholds access, it never grants any. A writeFiles
	entry that is a directory is refused (ConfigError): it would grant the whole directory. cwd and tmpDir must exist (they
	are the role's working files), and so must each writeSubdirs entry.
	"""
	if writeCwd and writeSubdirs:
		raise config.ConfigError("writeSubdirs grants a part of a worktree that is read-only: writeCwd must be False")
	writable = [os.path.realpath(tmpDir)]
	if writeCwd:
		writable = _unique([os.path.realpath(cwd), *writable])
	worktree = os.path.realpath(cwd)
	for sub in writeSubdirs:
		target = os.path.realpath(os.path.join(cwd, sub))
		if target == worktree or not _within(target, worktree):
			raise config.ConfigError(f"writable subdirectory {sub} resolves outside the worktree: refused")
		writable = _unique([*writable, target])
	for path in extraWrite:
		expanded = os.path.expanduser(path)
		if os.path.exists(expanded):
			writable = _unique([*writable, os.path.realpath(expanded)])
	for path in writeFiles:
		expanded = os.path.expanduser(path)
		if os.path.isdir(expanded):
			raise config.ConfigError(f"{path} is listed as a single write file but is a directory: refused")
		if os.path.exists(expanded):
			writable = _unique([*writable, os.path.realpath(expanded)])
	readable = _unique([os.path.realpath(cwd), *writable])
	for path in readPaths:
		expanded = os.path.expanduser(path)
		if os.path.exists(expanded):
			readable = _unique([*readable, os.path.realpath(expanded)])
	return writable, readable


def restrictionFor(cwd, tmpDir, extraWrite=(), extraRead=(), writeCwd=True, writeSubdirs=()):
	"""The preexec for a role process run in the worktree at cwd with its temp dir tmpDir (rootsFor decides the lists).

	extraWrite: the executor session directories, added to the configured extra write paths. extraRead: read
	roots on top of the configured ones (role_limits: the worktree's git dir and the main common git dir; tests: the
	interpreter that runs a test child). writeCwd=False makes the worktree read-only for the role (a reviewer or verifier:
	only the topic's temp dir and session state stay writable). writeSubdirs (with writeCwd=False) adds worktree-
	relative directories the role may write (spec-planner: plans/tests). Refuses (LandlockUnavailable) when the kernel has no
	Landlock, and (GitDirWritable) when a git dir lies under a writable root: a role never runs unrestricted. Before the
	lists are made, the configured files that are missing are created empty (ensureFiles).
	"""
	if not available():
		raise LandlockUnavailable("Landlock ABI 3 or higher is required: refusing to start the role unrestricted")
	writable, readable = filesystemRoots(cwd, tmpDir, extraWrite, extraRead, writeCwd, writeSubdirs)
	return functools.partial(restrictProcess, writable, readable)


def filesystemRoots(cwd, tmpDir, extraWrite, extraRead, writeCwd, writeSubdirs):
	"""Validate the common path policy before either kernel isolation backend is selected."""
	ensureFiles(config.driverValue("driver_landlock_create_file_paths"))
	writable, readable = rootsFor(cwd, tmpDir, [*config.driverValue("driver_landlock_extra_write_paths"), *extraWrite],
		[*config.driverValue("driver_landlock_read_paths"), *extraRead],
		writeFiles=config.driverValue("driver_landlock_write_file_paths"), writeCwd=writeCwd, writeSubdirs=writeSubdirs)
	state = os.path.realpath(os.path.expanduser(config.driverValue("driver_state_dir")))
	if any(_within(state, path) or _within(path, state) for path in readable):
		raise config.ConfigError("driver state overlaps a role grant: refusing to start the role")
	for root in (config.driverValue("driver_wheels"), "~/.cache/uv", "~/.cargo", str(config.CONFIG_DIR), str(config.CONFIG_DIR.parent / "driver"),
			str(config.CONFIG_DIR.parent / "hooks")):
		protected = os.path.realpath(os.path.expanduser(root))
		if any(_within(protected, path) or _within(path, protected) for path in writable):
			raise config.ConfigError(f"writable grant overlaps protected path {root}: refusing to start the role")
	for gitDir in git.gitDirs(cwd):
		if any(_within(gitDir, path) for path in writable):
			raise GitDirWritable(f"git dir {gitDir} lies under a writable root: refusing to start the role")
	return writable, readable
