"""Landlock: a kernel rule that limits what a process may read and write, for any CLI and without its cooperation.

A role process (the claude the adapter starts) gets two lists of roots. Write roots get write, read and execute rights
under them; read roots get read and execute rights only. Every other path is denied for read, write and execute.
The driver grants the role its scoped checkout, topic scratch space and selected session state. Shared tools and
caches are read-only. Git metadata is never writable. ABI 3 is required to mediate file truncation.
The kernel calls are in landlock_rules.py.
"""

import functools
import os

from driver import config, git, landlock_rules
from driver.landlock_rules import MIN_ABI, abiVersion, restrictProcess

RULES_FILE = os.path.abspath(landlock_rules.__file__)  # also a program (commandPrefix)


class LandlockUnavailable(Exception):
	"""The kernel has no Landlock."""


class GitDirWritable(Exception):
	"""A git dir lies under a writable root: the limit could not keep a role from writing it."""


def available():
	return abiVersion() >= MIN_ABI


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


def commandPrefix(python, cwd, tmpDir, extraRead=()):
	"""The argv in front of a command that must run under these rules although no preexec reaches it: inside the gate sandbox,
	which cannot be set up from within a Landlock domain. python runs landlock_rules.py, which sets the rules and becomes the
	command. The grants are rootsFor's from the same configured paths as a role's: write under cwd and tmpDir and to the
	configured single files, read under driver_landlock_read_paths, plus extraRead. driver_landlock_extra_write_paths is left
	out: only cwd and tmpDir are writable in the sandbox."""
	writable, readable = rootsFor(cwd, tmpDir, [], [*config.driverValue("driver_landlock_read_paths"), *extraRead],
		writeFiles=config.driverValue("driver_landlock_write_file_paths"))
	grants = [("--rw", path) for path in writable] + [("--ro", path) for path in readable if path not in writable]
	return [python, "-I", "-S", "-B", RULES_FILE, *(item for grant in grants for item in grant), "--"]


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
