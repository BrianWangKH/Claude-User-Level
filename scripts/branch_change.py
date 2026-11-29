"""The change a branch makes and the files of its checkout, for the session tools (skills/agent-common/related-tests.py
and suite-log.py, skills/refactor/removed-table.py): the checkout holding a directory, its diff base, the paths
changed since then, its untracked files and the repo's test paths. In scripts/ because the tools of more than one
skill import it, and a sandboxed session reads scripts/: the standard library, config/ (homeconfig) and scripts/
only, never hooks/.

Three rules the quality gates keep in hooks/lib/qg_common.py are mirrored here, each naming the function it
mirrors; a test (not included in the public version) runs both on the same repos and patterns, so a mirror can't drift
silently:
- diffBase: the merge-base of HEAD with the integration branch (homeconfig.integrationBase: the local main in
  local mode, origin's default branch in PR mode), the base the gates diff against, except while a merge is in
  progress: the gates then use the base the merge commit will have (qg_common.defaultBase), this one doesn't;
- untracked: the untracked files git doesn't ignore, the hooks' state directory aside;
- testPatterns: the "tests" entries of .claude/guard-paths.json as committed at that base, never the branch's copy.
pathMatches, how such an entry matches a repo-relative path, is not a mirror: it is scripts/path_patterns.py's,
which qg_common imports too.

Unusable: the change can't be read (no git checkout, no diff base, a guard-paths.json that isn't JSON); a tool
reports it and exits non-zero, never an empty result.
"""

import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "config"))  # homeconfig
import homeconfig  # noqa: E402
from path_patterns import globRegex, matchesAny, pathMatches  # noqa: E402,F401  (the gates' own rule)

GUARD_PATHS_FILE = os.path.join(".claude", "guard-paths.json")  # qg_common.GUARD_PATHS_FILE
HOOK_STATE = homeconfig.FLOW_RECORD[0]  # the hooks' state directory at a checkout's root


class Unusable(Exception):
	"""The branch's change can't be read (module doc)."""


def git(root, *args):
	"""git's stdout in root, bytes that aren't UTF-8 kept (surrogateescape); CalledProcessError when it fails."""
	result = subprocess.run(["git", "-C", root, *args], capture_output=True, check=True)
	return result.stdout.decode("utf-8", "surrogateescape")


def checkoutRoot(directory):
	"""The root of the git checkout holding directory; Unusable outside one."""
	try:
		return git(directory, "rev-parse", "--show-toplevel").strip()
	except (OSError, subprocess.CalledProcessError) as error:
		raise Unusable(f"{directory}: not a git checkout") from error


def diffBase(root):
	"""The diff base commit of the checkout; Unusable without one. Mirrors qg_common.diffBase / defaultBase except
	while a merge is in progress (module doc)."""
	base, why = homeconfig.integrationBase(root)
	if not base:
		raise Unusable(f"no diff base: {why}")
	return base


def untracked(root):
	"""The untracked files git doesn't ignore, the hooks' state aside. Mirrors qg_common.untracked."""
	listed = git(root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
	return [path for path in listed if path and path != HOOK_STATE and not path.startswith(HOOK_STATE + "/")]


def differingPaths(root, commit):
	"""The tracked paths that differ between commit and the working tree (a rename is its old and its new path).
	Every option that decides what git lists is given here, so the user's and the repo's diff settings (an external
	diff, textconv, diff.relative, diff.ignoreSubmodules, diff.renames) change nothing; -z keeps paths unquoted."""
	listed = git(root, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color",
		"--no-relative", "--ignore-submodules=none", commit, "--")
	return [path for path in listed.split("\0") if path]


def changedPaths(root, base):
	"""The repo-relative paths that differ between base and the working tree, sorted: added, changed and deleted
	files (a rename is its old and its new path) and the untracked files."""
	return sorted({*differingPaths(root, base), *untracked(root)})


def testPatterns(root, base):
	"""The "tests" entries of GUARD_PATHS_FILE as committed at base; None when the file isn't there. Unusable when
	it isn't a JSON object with a list of strings. Mirrors qg_common.committedJson and loadConfig's reading of it."""
	shown = subprocess.run(["git", "-C", root, "show", f"{base}:{GUARD_PATHS_FILE}"], capture_output=True)
	if shown.returncode != 0:
		return None
	try:
		patterns = json.loads(shown.stdout.decode("utf-8", "replace")).get("tests") or []
	except (ValueError, AttributeError) as error:
		raise Unusable(f"{GUARD_PATHS_FILE} at {base[:12]} can't be read: {error}") from error
	if not isinstance(patterns, list) or not all(isinstance(pattern, str) for pattern in patterns):
		raise Unusable(f"{GUARD_PATHS_FILE} at {base[:12]}: \"tests\" is not a list of paths")
	return patterns


def repoPath(root, given, directory):
	"""A path given on the command line (absolute, or relative to directory) as a repo-relative path; ValueError
	for one outside the repo."""
	relative = os.path.relpath(os.path.join(os.path.realpath(directory), given), os.path.realpath(root))
	if relative == os.pardir or relative.startswith(os.pardir + os.sep) or os.path.isabs(relative):
		raise ValueError(f"{given}: outside the repo {root}")
	return relative.replace(os.sep, "/")
