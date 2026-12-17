"""The conflict-marker checks of a merge, one copy for the merge-origin node and the merge-commit guard hook.

Two readings of the markers, each with its own pattern in config/home.json driver section:
- markedPaths (the merge-origin node's completion check): a conflicted file whose worktree text still has a line matching
  driver_merge_conflict_marker_pattern (`<<<<<<<`, `=======`, `>>>>>>>`) is not resolved; the merge is not committed.
- leftovers (the merge-commit guard hook): a marker line matching driver_merge_conflict_guard_marker_pattern (`<<<<<<<`,
  `>>>>>>>`, `|||||||`; `=======` is left out, because Markdown uses it as a heading underline) in the index or the worktree
  of a changed file, when neither parent has that line: a line both sides already had is content, not a leftover.
conflictedPaths (unmerged files) and mergeInProgress (MERGE_HEAD) are the shared facts both readings rest on.

Every git call goes through an injected runner, runner(cwd, *args) -> stdout text, which raises git.GitError on a failed
command. The default is driver.git.git. The module imports no LangGraph: the hook process loads it too.
"""

import os
import re
import subprocess

from driver import config, git


def markedLines(text, pattern):
	"""The lines of text that the compiled pattern matches, each line tested alone. None or binary text has none."""
	if text is None or "\0" in text:
		return []
	return [line for line in text.splitlines() if pattern.match(line)]


def markedPaths(cwd, paths):
	"""The paths whose worktree file still has a line matching driver_merge_conflict_marker_pattern (per line, multiline). A
	removed path has no content to check. An unreadable file raises OSError: it is not verified."""
	pattern = re.compile(config.driverValue("driver_merge_conflict_marker_pattern"), re.MULTILINE)
	marked = []
	for path in paths:
		target = os.path.join(cwd, path)
		if not os.path.lexists(target):
			continue
		with open(target, "rb") as handle:
			text = handle.read().decode("utf-8", errors="replace")
		if pattern.search(text):
			marked.append(path)
	return marked


def conflictedPaths(cwd, runner=git.git):
	"""The unmerged paths of the index (git diff --diff-filter=U), in git's order."""
	output = runner(cwd, "diff", "--name-only", "--diff-filter=U", "-z")
	return [path for path in output.split("\0") if path]


def mergeInProgress(cwd, runner=git.git):
	"""True while a merge is in progress (MERGE_HEAD exists)."""
	try:
		runner(cwd, "rev-parse", "-q", "--verify", "MERGE_HEAD")
		return True
	except git.GitError:
		return False


def _show(root, spec):
	"""The bytes git shows for a spec (a blob), or None when it does not exist."""
	done = subprocess.run(["git", "-C", root, "show", spec], capture_output=True, timeout=30, check=False)
	return done.stdout if done.returncode == 0 else None


def _worktreeBytes(root, path):
	try:
		with open(os.path.join(root, path), "rb") as handle:
			return handle.read()
	except OSError:
		return None


def _lines(data):
	if data is None or b"\0" in data:
		return []
	return data.decode("utf-8", errors="replace").splitlines()


def _changedNames(root):
	names = git.git(root, "diff", "--name-only", "-z", "HEAD").split("\0")
	names += git.git(root, "diff", "--cached", "--name-only", "-z", "HEAD").split("\0")
	return sorted({name for name in names if name})


def leftovers(root):
	"""["path:line (where): text"] for guard marker lines in the index or the worktree of a changed file that neither
	parent has. Read with git show, so a blob that does not exist is simply not there."""
	pattern = re.compile(config.driverValue("driver_merge_conflict_guard_marker_pattern"))
	found = []
	for path in _changedNames(root):
		parents = set(_lines(_show(root, f"HEAD:{path}"))) | set(_lines(_show(root, f"MERGE_HEAD:{path}")))
		sources = (("staged", _show(root, f":0:{path}")), ("working tree", _worktreeBytes(root, path)))
		for where, data in sources:
			for number, text in enumerate(_lines(data), 1):
				if pattern.match(text) and text not in parents:
					found.append(f"{path}:{number} ({where}): {text[:80]}")
	return list(dict.fromkeys(found))
