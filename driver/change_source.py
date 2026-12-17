"""The one source of the changed files and the diff base that the gates read.

A gate asks current() for its file list (changes(cwd)) and, when it runs over a committed range, for the range text
(rangeOf(cwd)). Two sources exist:
- WorktreeSource (the default): the uncommitted change of the worktree (git status, git.changedFiles). No range.
- CommittedSource(targetOf): the branch's own changes after a merge, the commits merge-base(target, HEAD)..HEAD, with the
  target ref read by targetOf(cwd) (the ref merge_origin merged). Its file list is the diff of the merge-base to HEAD.

The minor-fix graph runs the pre-commit gates with the default. The merge-stage nodes run inside using(CommittedSource(...)),
so every gate they call reads the committed range without any gate's signature changing. A git failure raises git.GitError:
the gates turn it into an error, never a pass.
"""

import contextlib
import contextvars

from driver import git

ADDED = "A"
MODIFIED = "M"
TYPE_CHANGED = "T"
COPIED = "C"
RENAMED = "R"


class WorktreeSource:
	"""The uncommitted change of the worktree at cwd (every path git status lists). It has no range."""

	def changes(self, cwd):
		return git.changedFiles(cwd)

	def rangeOf(self, cwd):
		return None


class CommittedSource:
	"""The commits of the branch since its merge-base with the target: merge-base(target, HEAD)..HEAD. targetOf(cwd) returns
	the full ref of the target (refs/heads/<name> or refs/remotes/origin/<name>)."""

	def __init__(self, targetOf):
		self._targetOf = targetOf

	def base(self, cwd):
		return git.git(cwd, "merge-base", self._targetOf(cwd), "HEAD").strip()

	def rangeOf(self, cwd):
		"""The range text `<base>..HEAD`, or None when the branch has no commit of its own (base is HEAD)."""
		base = self.base(cwd)
		head = git.git(cwd, "rev-parse", "HEAD").strip()
		return None if base == head else f"{base}..HEAD"

	def changes(self, cwd):
		"""Every path the range changes, as git.changedFiles entries: a rename lists its new and old path (both R), a copy
		its new path as added, a deletion D. diff -M (renames) and -z (paths are not quoted)."""
		output = git.git(cwd, "diff", "--name-status", "-z", "-M", self.base(cwd), "HEAD", "--")
		return parseNameStatus(output)


def parseNameStatus(output):
	"""The entries of `git diff --name-status -z`: a status field then its path (two paths for R and C)."""
	fields = output.split("\0")
	changes = []
	index = 0
	while index < len(fields):
		status = fields[index]
		index += 1
		if not status:
			continue
		letter = status[0]
		if letter in (RENAMED, COPIED):
			original, path = fields[index], fields[index + 1]
			index += 2
			if letter == RENAMED:
				changes.append({"path": path, "status": RENAMED})
				changes.append({"path": original, "status": RENAMED})
			else:
				changes.append({"path": path, "status": ADDED})
			continue
		path = fields[index]
		index += 1
		changes.append({"path": path, "status": MODIFIED if letter == TYPE_CHANGED else letter})
	return changes


_current = contextvars.ContextVar("change_source", default=WorktreeSource())


def current():
	"""The source the gates read now: the worktree's, unless a merge-stage node set a committed one with using()."""
	return _current.get()


@contextlib.contextmanager
def using(source):
	"""Makes source the current one for the calls in the block, then restores the previous one."""
	token = _current.set(source)
	try:
		yield source
	finally:
		_current.reset(token)
