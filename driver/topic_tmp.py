"""The topic of a worktree and the topic's own temp directory, for a role process.

The topic is the last part of the worktree's branch, <type>/<scope>/<topic> (CLAUDE.md "Git"); the number of parts is
driver_topic_branch_parts_count. The temp directory is <driver_role_tmp_root with the uid>/<topic>, and each role
gets its own directory below it (role_limits.forRole). The root is apart from the sandbox temp directory of ordinary
sessions. Each directory is refused (TmpDirError, with the reason) unless it is this user's own real directory: a
symlink, another user's directory or a symlinked root is refused, and nothing falls back to a shared directory.
"""

import os
import re
import stat

from driver import config, git


class TopicError(Exception):
	"""The worktree's branch does not name a topic."""


class TmpDirError(Exception):
	"""No usable own temp directory for the topic (module doc)."""


def topicOf(cwd):
	"""The topic: the last part of the worktree's branch, which must have driver_topic_branch_parts_count parts and match
	driver_topic_allowed_pattern whole. Any other character is a refusal, never a silent rewrite."""
	try:
		branch = git.git(cwd, "symbolic-ref", "--short", "-q", "HEAD").strip()
	except git.GitError as error:
		raise TopicError(f"{cwd} has no branch (detached HEAD?): {error}") from error
	parts = branch.split("/")
	if len(parts) != config.driverValue("driver_topic_branch_parts_count") or not all(parts):
		raise TopicError(f"branch {branch!r} is not <type>/<scope>/<topic>: no topic")
	topic = parts[-1]
	if not re.fullmatch(config.driverValue("driver_topic_allowed_pattern"), topic):
		raise TopicError(f"topic {topic!r} of branch {branch!r} has a character outside driver_topic_allowed_pattern: refused")
	return topic


def tmpRoot():
	"""The driver's temp root with the uid filled in (driver_role_tmp_root)."""
	return config.driverValue("driver_role_tmp_root").format(uid=os.getuid())


def ownTmpDir(topic, root=None):
	"""<root>/<topic>, created and checked (module doc); TmpDirError otherwise. root defaults to tmpRoot()."""
	if not topic or topic in (".", "..") or os.path.basename(topic) != topic:
		raise TmpDirError(f"{topic!r} is not one directory name; no temp directory")
	base = root if root is not None else tmpRoot()
	path = os.path.join(base, topic)
	for where, make in ((base, os.makedirs), (path, os.mkdir)):  # the root first: through a symlinked root nothing is made
		try:
			make(where)
		except FileExistsError:
			pass
		except (OSError, ValueError) as error:
			raise TmpDirError(f"temp directory {where}: {error}") from error
		ownRealDir(where)
	return path


def roleTmpDir(topic, role, root=None):
	"""<topic directory>/<role>, created and checked like the topic's own directory."""
	return ownTmpDir(role, ownTmpDir(topic, root))


def ownRealDir(path):
	"""TmpDirError unless path is a real directory (not a symlink to one) owned by this user."""
	try:
		info = os.lstat(path)
	except OSError as error:
		raise TmpDirError(f"temp directory {path}: {error}") from error
	if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
		raise TmpDirError(f"temp directory {path} is not a real directory (a symlink or another file): refused")
	if info.st_uid != os.getuid():
		raise TmpDirError(f"temp directory {path} is owned by uid {info.st_uid}, not {os.getuid()}: refused")
