"""The red-check input of a qa round: the topic's test files, which the check puts over the base commit, and the pytest node
ids (cases) of the test functions this round adds or changes.

topicTestFiles compares the worktree with the base commit, so it holds the test files of every round, committed or not, with
their helpers and data files (any extension) and the test files the topic removed. Which path is a test comes from the guard
file as committed at the base (tests and qaConfig, the paths no developer may change): the developer's work, committed or not,
is never in it, and no role can move a path into it. No guard, or one without tests, is an error.
changedCases reads the uncommitted change (git.changedFiles, against HEAD) of the guard's test files of the language's
extensions; a new or untracked file has every test of it as a case, a changed file has the tests
whose lines the change adds (git diff -U0 HEAD: the added line numbers, no context). A deleted file has no case.
The names (test function prefix, test class prefix) come from home.json; nothing is hard-coded here.
That is pytest. red_cases_node.py has the node, which picks the way of the repository's language.
"""

import ast
import os
import re

from driver import commit_node, config, git, path_rules, role_guard

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
UNTRACKED = "?"
DELETED = "D"


def hunksOf(cwd, path):
	"""(first line, line count) of each place the uncommitted change touches in path (git diff against HEAD, no context lines). A
	count of 0 is a deletion after that line."""
	matches = filter(None, map(HUNK.match, git.git(cwd, "diff", "-U0", "HEAD", "--", path).splitlines()))
	return [(int(match.group(1)), int(match.group(2)) if match.group(2) is not None else 1) for match in matches]


def addedLines(cwd, path):
	"""The 1-based line numbers the uncommitted change adds to path."""
	return {line for start, count in hunksOf(cwd, path) for line in range(start, start + count)}


def isTestName(name, prefix):
	return name.startswith(prefix)


def testsOf(path, module):
	"""(pytest node id, the nodes it is made of: its class if any, then its def) of each test of a parsed module. A test function
	is a top-level def with the function prefix; a test method is a def with the function prefix in a class with the class
	prefix (pytest's default collection rules, the names from home.json)."""
	functionPrefix = config.driverValue("driver_red_check_test_function_prefix")
	classPrefix = config.driverValue("driver_red_check_test_class_prefix")
	functionTypes = (ast.FunctionDef, ast.AsyncFunctionDef)
	for node in module.body:
		if isinstance(node, functionTypes) and isTestName(node.name, functionPrefix):
			yield f"{path}::{node.name}", (node,)
		elif isinstance(node, ast.ClassDef) and isTestName(node.name, classPrefix):
			for member in node.body:
				if isinstance(member, functionTypes) and isTestName(member.name, functionPrefix):
					yield f"{path}::{node.name}::{member.name}", (node, member)


def caseIdsOf(path, source, changed):
	"""The pytest node ids of the tests of source that the change touches (changed: the added lines, None: all)."""
	def touched(node):
		return changed is None or any(line in changed for line in range(node.lineno, node.end_lineno + 1))

	return [case for case, nodes in testsOf(path, ast.parse(source, filename=path)) if touched(nodes[-1])]


def testGuard(cwd, base):
	"""The guard's lists as committed at base. ValueError when there is none or it names no test path: nothing then tells a
	test from the developer's code."""
	guard = role_guard.readGuard(cwd, git.git, base)
	if not guard or not guard["tests"]:
		raise ValueError(config.driverValue("driver_red_check_no_guard_text").format(
			file=config.driverValue("driver_role_guard_paths_file")))
	return guard


def topicTestFiles(cwd, base, guard):
	"""The test paths that differ between base and the worktree, sorted: committed, uncommitted and untracked, a removed one
	too. A path the commit node never stages is left out, as it is no part of the topic."""
	changed = git.git(cwd, "diff", "--name-only", "--no-renames", "-z", base, "--").split("\0")
	untracked = git.git(cwd, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
	paths, _ = commit_node.splitPaths(path for path in [*changed, *untracked] if path)
	return [path for path in paths if path_rules.matchesAny(path, guard["tests"] + guard["qaConfig"])
		and not role_guard.isPlaceholder(os.path.join(cwd, path))]


def changedPaths(cwd, extensions, guard):
	"""{path: whether it is new} of the guard's test files with one of the extensions that the uncommitted change in cwd adds or
	changes."""
	seen = {}
	for change in git.changedFiles(cwd):
		path = change["path"]
		if change["status"] == DELETED or not path.endswith(tuple(extensions)) or path in seen:
			continue
		if not path_rules.matchesAny(path, guard["tests"]) or not os.path.isfile(os.path.join(cwd, path)):
			continue
		seen[path] = change["status"] == UNTRACKED
	return seen


def changedCases(cwd, extensions, guard):
	"""The node ids of the test functions the uncommitted change in cwd adds or changes (changedPaths). Raises the same errors as
	the git and file reads it makes."""
	cases = []
	for path, isNew in changedPaths(cwd, extensions, guard).items():
		with open(os.path.join(cwd, path), encoding="utf-8") as handle:
			cases.extend(caseIdsOf(path, handle.read(), None if isNew else addedLines(cwd, path)))
	return cases
