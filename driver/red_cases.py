"""The red-check input of a qa round: the test files qa's uncommitted change touches and the pytest node ids (cases) of the
test functions it adds or changes.

changedCases reads the worktree's uncommitted change (git.changedFiles, against HEAD). A file of the language's extensions
that still exists is a test file; a new or untracked file has every test of it as a case, a changed file has the tests
whose lines the change adds (git diff -U0 HEAD: the added line numbers, no context). A deleted file has no case.
The names (test function prefix, test class prefix) come from home.json; nothing is hard-coded here.
redCasesNode is the node kind: it writes red_check_files and red_check_cases, and an empty case list is left for the
graph to send to the flow judge (never a silent pass).
"""

import ast
import os
import re

from driver import config, git

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
UNTRACKED = "?"
DELETED = "D"


def addedLines(cwd, path):
	"""The 1-based line numbers the uncommitted change adds to path (git diff against HEAD, no context lines)."""
	added = set()
	for line in git.git(cwd, "diff", "-U0", "HEAD", "--", path).splitlines():
		match = HUNK.match(line)
		if match:
			start = int(match.group(1))
			count = int(match.group(2)) if match.group(2) is not None else 1
			added.update(range(start, start + count))
	return added


def isTestName(name, prefix):
	return name.startswith(prefix)


def caseIdsOf(path, source, changed):
	"""The pytest node ids of the test functions and test methods of source that the change touches (changed is None: all).
	A test function is a top-level def with the function prefix; a test method is a def with the function prefix in a
	class with the class prefix (pytest's default collection rules, the names from home.json)."""
	functionPrefix = config.driverValue("driver_red_check_test_function_prefix")
	classPrefix = config.driverValue("driver_red_check_test_class_prefix")

	def touched(node):
		return changed is None or any(line in changed for line in range(node.lineno, node.end_lineno + 1))

	functionTypes = (ast.FunctionDef, ast.AsyncFunctionDef)
	ids = []
	for node in ast.parse(source, filename=path).body:
		if isinstance(node, functionTypes) and isTestName(node.name, functionPrefix) and touched(node):
			ids.append(f"{path}::{node.name}")
		elif isinstance(node, ast.ClassDef) and isTestName(node.name, classPrefix):
			for member in node.body:
				if isinstance(member, functionTypes) and isTestName(member.name, functionPrefix) and touched(member):
					ids.append(f"{path}::{node.name}::{member.name}")
	return ids


def changedCases(cwd, extensions):
	"""(files, cases) of the uncommitted change in cwd: files are the existing changed files with one of the extensions, cases
	the node ids of their added or changed test functions. Raises the same errors as the git and file reads it makes."""
	files, cases = [], []
	for change in git.changedFiles(cwd):
		path = change["path"]
		if change["status"] == DELETED or not path.endswith(tuple(extensions)) or path in files:
			continue
		if not os.path.isfile(os.path.join(cwd, path)):
			continue
		files.append(path)
		changed = None if change["status"] == UNTRACKED else addedLines(cwd, path)
		with open(os.path.join(cwd, path), encoding="utf-8") as handle:
			cases.extend(caseIdsOf(path, handle.read(), changed))
	return files, cases


def redCasesNode(extensions):
	"""The red-cases node kind: writes red_check_files and red_check_cases from qa's uncommitted change. No case is written as an
	empty list with the text in message; a read or parse error is the same (the graph sends both to the flow judge)."""
	def node(state):
		try:
			files, cases = changedCases(state["cwd"], extensions)
		except (OSError, SyntaxError, ValueError, git.GitError) as error:
			text = f"{config.driverValue('driver_red_check_error_prefix')}cannot read qa's test cases: {error}"
			return {"red_check_files": [], "red_check_cases": [], "message": text}
		if not cases:
			text = config.driverValue("driver_red_check_no_new_cases_text")
			return {"red_check_files": files, "red_check_cases": [], "message": text}
		return {"red_check_files": files, "red_check_cases": cases, "message": ""}

	return node
