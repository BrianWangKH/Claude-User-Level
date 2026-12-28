"""The content a gate tests: a clean export of exactly what the commit holds.

A gate that ran in the topic's worktree could pass because of a file the commit leaves out: one git ignores (by any rule:
.gitignore, .git/info/exclude, core.excludesFile), one the commit node never stages, or one left by an earlier run. So the
gates of the driver run in a directory made here from a git tree, and removed afterwards. Files left out are no violation
and are not touched; a gate that failed names them, because the cause may be that it needs one.

The tree:
- committed: HEAD's tree (the gates after a commit or a merge).
- a merge in progress: the index plus the tracked files changed since (what merge_complete commits, once resolved).
- else: HEAD plus the paths the commit node stages (commit_node.splitPaths). implementation.commitStep compares this tree
  with the committed one.

The export has its own git dir beside it: HEAD, MERGE_HEAD and an index of its own over the worktree's common git dir, so
the gates' git calls answer as in the worktree. It never points at the worktree's git dir: git rewrites <git dir>/gitdir to
the checkout that names it (setup.c update_linked_gitdir), and a prune would then drop the worktree.

Any failure raises (git.GitError or OSError): the gate is then an error, never a pass.
"""

import contextlib
import copy
import os
import shutil
import tempfile
from typing import NamedTuple

from driver import commit_node, config, git, given_programs, role_guard

GIT_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")  # nothing a config names runs here
MERGE_HEAD = "MERGE_HEAD"


class Content(NamedTuple):
	path: str  # the export: what a gate gets as its cwd
	tree: str  # the id of the git tree it holds
	worktree: str
	changed: list  # the worktree's changed paths that are not in the tree

	def localized(self, value):
		"""value with the export's path replaced by the worktree's: the export is gone when a person or a role reads it."""
		if isinstance(value, str):
			return value.replace(self.path, self.worktree)
		if isinstance(value, dict):
			return {key: self.localized(item) for key, item in value.items()}
		if isinstance(value, list):
			return [self.localized(item) for item in value]
		return value

	def explained(self, status, message):
		"""The localized message of a gate that runs the repo's tests; a failure names the files that were left out."""
		message = self.localized(message)
		if status not in ("block", "error"):
			return message
		left = sorted({*self.changed, *ignoredPaths(self.worktree)})
		if not left:
			return message
		shown = left[:config.driverValue("driver_tested_content_left_out_max_count")]
		note = config.driverValue("driver_tested_content_left_out_text").format(count=len(left), paths=", ".join(shown))
		return f"{message}\n{note}"


def ignoredPaths(cwd):
	"""What git ignores in cwd, a wholly ignored directory as one entry; without the driver's own state and plans/."""
	own = [*config.driverValue("driver_role_guard_ignored_patterns"), config.driverValue("driver_create_worktree_plan_dir")]
	output = git.git(cwd, *GIT_OPTIONS, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
	return [path for path in output.split("\0") if path and not role_guard.matchesAny(path.rstrip("/"), [one.rstrip("/") for one in own])]


def makeGitDir(cwd, directory):
	"""A git dir of its own over cwd's common git dir. True when a merge is in progress in cwd."""
	gitDir, commonDir = git.gitDirs(cwd)
	os.mkdir(directory)
	with open(os.path.join(directory, "commondir"), "w", encoding="utf-8") as handle:
		handle.write(commonDir + "\n")
	shutil.copyfile(os.path.join(gitDir, "HEAD"), os.path.join(directory, "HEAD"))
	merging = os.path.isfile(os.path.join(gitDir, MERGE_HEAD))
	if merging:
		shutil.copyfile(os.path.join(gitDir, MERGE_HEAD), os.path.join(directory, MERGE_HEAD))
		shutil.copyfile(os.path.join(gitDir, "index"), os.path.join(directory, "index"))
	return merging


def pendingTree(cwd, index, merging):
	"""(tree id, changed paths left out) of what the next commit in cwd will hold, built in the index file index."""
	changed = commit_node.statusPaths(git.git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
	env = {"GIT_INDEX_FILE": index}
	if merging:
		stage = sorted(set(git.git(cwd, *GIT_OPTIONS, "diff", "--name-only", "-z", env=env).split("\0")) - {""})
		left = git.git(cwd, *GIT_OPTIONS, "ls-files", "--others", "--exclude-standard", "-z", env=env).split("\0")
	else:
		git.git(cwd, *GIT_OPTIONS, "read-tree", "HEAD", env=env)
		stage, left = commit_node.splitPaths(changed)
	if stage:
		git.git(cwd, *GIT_OPTIONS, "--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul",
			stdin=commit_node.pathspecText(stage), env=env)
	return git.git(cwd, *GIT_OPTIONS, "write-tree", env=env).strip(), [path for path in left if path]


def copyRecords(cwd, export):
	"""The driver's records a gate reads in its checkout (the static gate's diff base). The export holds the repo's own
	symlinks: a record is never written through one, which could replace a file outside the export."""
	for name in config.driverValue("driver_tested_content_records"):
		source = os.path.join(cwd, name)
		if not os.path.isfile(source):
			continue
		target = os.path.join(export, name)
		folder = os.path.dirname(target)
		if os.path.realpath(folder) != os.path.join(os.path.realpath(export), os.path.dirname(name)):
			raise OSError(f"{name} goes through a symlink the repository holds")
		os.makedirs(folder, exist_ok=True)
		if os.path.lexists(target):
			os.remove(target)  # the export's own checkout of a tracked path
		shutil.copyfile(source, target)


@contextlib.contextmanager
def exported(cwd, committed=False):
	"""The Content of cwd for the block: HEAD's when committed, else what the next commit will hold."""
	with tempfile.TemporaryDirectory(prefix=config.driverValue("driver_tested_content_tmp_prefix"),
			ignore_cleanup_errors=True) as scratch:
		scratch = os.path.realpath(scratch)
		gitDir, export = os.path.join(scratch, "git"), os.path.join(scratch, "tree")
		merging = makeGitDir(cwd, gitDir)
		if committed:
			tree = treeOfHead(cwd)
			changed = commit_node.statusPaths(git.git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
		else:
			tree, changed = pendingTree(cwd, os.path.join(gitDir, "index"), merging)
		os.mkdir(export)
		with open(os.path.join(export, ".git"), "w", encoding="utf-8") as handle:
			handle.write(f"gitdir: {gitDir}\n")
		git.git(export, *GIT_OPTIONS, "read-tree", tree)
		git.git(export, *GIT_OPTIONS, "checkout-index", "--all", "--index")  # not git archive: export-ignore drops files
		git.git(export, *GIT_OPTIONS, "read-tree", "-m", "HEAD")  # a gate sees the change as uncommitted, as in the worktree
		copyRecords(cwd, export)
		with git.exportOf(export, cwd, tree):
			yield Content(export, tree, str(cwd), changed)


def treeOfHead(cwd):
	return git.git(cwd, "rev-parse", "HEAD^{tree}").strip()


def scanning(scanner, failure, committed=False, runsTests=False, baseRef=None, ownCopy=False):
	"""scanner(cwd, ...) run on the tested content of cwd. failure(message): the scanner's own error result, returned when
	the content cannot be made, so the gate is an error. runsTests: a failure's message names the files left out, and the
	built programs of the home are there for the run (given_programs.py). ownCopy: the scanner runs them in copies of the base
	it makes itself, which get the programs there (red_check.runCopy)."""
	if runsTests and not ownCopy:
		scanner = given_programs.giving(scanner, failure, baseRef)

	def scan(cwd, *args):
		try:
			with exported(cwd, committed) as content:
				result = scanner(content.path, *args)
				message = content.explained(result.status, result.message) if runsTests else content.localized(result.message)
		except (git.GitError, OSError) as error:
			return failure(f"{config.driverValue('driver_tested_content_error_reason')}: {error}")
		if hasattr(result, "_replace"):
			return result._replace(message=message)
		result = copy.copy(result)
		result.message = message
		if hasattr(result, "deferred"):
			result.deferred = content.localized(result.deferred)
		return result

	return scan
