"""PreToolUse(Bash) [every session, every agent]: no merge commit while a conflict is still in the files.

Only while a merge is in progress (MERGE_HEAD; feature-flow merge.md), for a Bash
command that commits (`git commit`, `git merge --continue`), in any session. Denies when
  - a file is still unmerged (driver/merge_conflicts.conflictedPaths), or
  - a changed file holds a conflict marker line that neither parent has (driver/merge_conflicts.leftovers, the
    driver_merge_conflict_guard_marker_pattern reading; `=======` is left out, as Markdown uses it as a heading underline).
A compound command (`git add f && git commit`) is checked before any of it runs, so the files are seen as
they were before its `git add`: the denial then says to run the earlier steps as their own call and the
commit alone.
The checks themselves live in driver/merge_conflicts.py (the merge-origin node completes a merge with the same
module); this file is the hook's shell: the command match, the merge-in-progress test and the deny text.

Reads: the hook input, git (through driver/merge_conflicts).
Writes: nothing.
Output: check(data) returns the PreToolUse deny, or None.
Fails: closed — a step of hook-entry.py's `pre` entry: an exception (a failing git query included) denies
the call.
Kind: rule — denies a merge commit while conflict markers remain
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio  # noqa: E402
import hookonly  # noqa: E402

if homepath.HOME_ROOT not in sys.path:  # the driver package (driver/merge_conflicts.py), beside hooks/
	sys.path.insert(0, homepath.HOME_ROOT)

from driver import git, merge_conflicts  # noqa: E402

COMMIT = re.compile(r"\bgit\b[^|;&]*\b(commit|merge\s+--continue)\b")
MAX_LISTED = 20


def compoundHint(command):
	"""The note for a commit chained after other steps, else ""."""
	match = COMMIT.search(command)
	before = command[:match.start()].strip() if match else ""
	if not before:
		return ""
	return ("\nThis command runs other steps before the commit (`" + before[:120] + "`), and the check ran before "
		"any of them: run those as their own Bash call first, then the commit alone.")


def deny(reason):
	return hookio.refuse("PreToolUse", reason)


def check(data):
	if data.get("hook_event_name") != "PreToolUse" or data.get("tool_name") != "Bash":
		return None
	command = (data.get("tool_input") or {}).get("command") or ""
	if not COMMIT.search(command):
		return None
	root = hookonly.gitRoot(data)
	if not root:
		return None
	if not merge_conflicts.mergeInProgress(root):
		return None
	gitDir = git.git(root, "rev-parse", "--absolute-git-dir").strip()
	unmerged = sorted(set(merge_conflicts.conflictedPaths(root)))
	if unmerged:
		return deny("merge-commit-guard: commit refused, these files are still unmerged: " + ", ".join(unmerged)
			+ ". Resolve each one (Edit), `git add` it with an explicit path, then commit." + compoundHint(command))
	found = merge_conflicts.leftovers(root)
	if found:
		listed = found[:MAX_LISTED] + ([f"... and {len(found) - MAX_LISTED} more"] if len(found) > MAX_LISTED else [])
		return deny("merge-commit-guard: commit refused, conflict markers that neither side of the merge has are "
			f"still in the files ({gitDir} has MERGE_HEAD):\n" + "\n".join(listed)
			+ "\nRemove them (Edit), `git add` those files again, then commit." + compoundHint(command))
	return None
