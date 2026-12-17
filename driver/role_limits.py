"""The limits of one role process: its Landlock preexec and its environment (TMPDIR = the topic's own temp directory).

roleLimits(cwd, executor) is the production restrict of RoleRunner (adapter.py). Any failure raises: the topic cannot be
read, the temp directory is refused, the executor has no home directory in config, Landlock is missing or a git dir
lies under a writable root. RoleRunner turns that into a not-ok role, so a role never runs unrestricted and never with
a shared temp directory.
"""

import os
from collections import namedtuple

from driver import config, git, landlock, topic_tmp

RoleLimits = namedtuple("RoleLimits", "preexec env")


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
	"""The executor's home directory (driver_executor_home_dirs, ~ not yet expanded): its read and write right."""
	homes = config.driverValue("driver_executor_home_dirs")
	if executor not in homes:
		raise config.ConfigError(f"executor {executor!r} has no home directory in driver_executor_home_dirs")
	return homes[executor]


def commonDirOf(gitDir):
	"""The main repository's common git dir, from a linked worktree's git dir <main>/.git/worktrees/<name>: the parent
	of worktrees/. Any other layout (a main checkout's own git dir, anything unknown) is GitLayoutError."""
	parent = os.path.dirname(gitDir)
	if os.path.basename(parent) != "worktrees":
		raise GitLayoutError(f"git dir {gitDir} is not a linked worktree's <common>/worktrees/<name>: refusing")
	return os.path.dirname(parent)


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
	preexec = landlock.restrictionFor(cwd, tmpDir, extraWrite=[os.path.expanduser(executorHome(executor))],
		extraRead=readGit, writeCwd=not readOnly and writeSubdirs is None, writeSubdirs=subdirs)
	return RoleLimits(preexec, {"TMPDIR": tmpDir})
