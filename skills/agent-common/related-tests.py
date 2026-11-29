#!/usr/bin/env python3
"""The test files related to a change, found by name with no map to maintain (a session tool: an agent runs it in
any repo as `bash ~/.claude/scripts/related-tests.sh`, its entry point): the test files whose text names a changed
file. It prints them and exits; it never runs a test (the caller's test command and its limits stay in charge).
Imports only the standard library, config/ (homeconfig) and the home's scripts/ (branch_change.py), never hooks/: a
sandboxed session can't read it.

Usage: related-tests.py [--relative-to <dir>] [<path>...]   (from anywhere inside the checkout)
  The changed files: the paths given (absolute, or relative to the working directory); with none, what the branch
  changed against its diff base, working tree and untracked files included (branch_change.py: the base the quality
  gates use), deleted files too.
  The test files: the files of the checkout under the "tests" entries of .claude/guard-paths.json as committed at
  the diff base, whose file name matches one of home.json hooks related_tests_file_globs (a helper, a fixture or a
  snapshot beside the tests is no test file).
  A test file is related when its text names a changed file as a whole word (not inside a longer word or a kebab
  name): by its file name (`foo_bar.py`, `home.json`), or for a Python file by its module name (`foo_bar`) unless
  that is one of related_tests_generic_stems (`test`, `conftest`: a word any file may hold). A file whose suffix
  is in related_tests_unnamed_suffixes (Markdown) names no test: a test that reads a skill's text would otherwise
  match every file of that name. A changed test file is related itself.
Output: stdout, the related test files, one per line, relative to the repo root, sorted. stderr, for each changed
  file which tests name it, then the changed files no test names. That list is the tool's limit and is always
  shown: Markdown, a config value, a file only run through a subprocess, a helper that a test reaches through
  another module, the tests beside a changed conftest; only the full run covers them.
  --relative-to <dir> (a directory of the repo, absolute or relative to the working directory: where the repo's test
  command runs, e.g. `src`): stdout holds only the related test files under <dir>, relative to it; the ones outside
  it are listed on stderr under `outside <dir>: run with their own command: <count>`, never dropped silently, and
  stdout may then be empty with exit 0.
Exit 0 at least one related test file found (printed, or with --relative-to listed as outside); 1 none (no test names the change, nothing changed, the repo names
no test paths, no diff base, not a git checkout): the reason on stderr and no path on stdout, so an empty list is
never passed on as "nothing to run"; 2 usage (a path outside the repo, a --relative-to that is no directory of it).
Fails: closed — a change or test paths it can't read is exit 1 with the reason, never an empty list.
"""

import argparse
import fnmatch
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "config"))  # homeconfig
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "scripts"))  # branch_change
import branch_change  # noqa: E402
import homeconfig  # noqa: E402

NAME = "related-tests"
PYTHON_SUFFIX = ".py"
# A name counts only when no word character or hyphen touches it: `clock` is not named by `clockwise`, `my_clock`
# or `wall-clock.py`.
WORD_START, WORD_END = r"(?<![\w-])", r"(?![\w-])"


def namesOf(path, settings):
	"""What a test file names the changed file path by (module doc): its file name and, for a Python file with a
	module name that isn't generic, that name; nothing for a suffix that names no test, nor for a path without a
	file name (git lists an untracked nested repository as `vendor/`)."""
	name = os.path.basename(path)
	if not name.strip() or name.endswith(tuple(settings["related_tests_unnamed_suffixes"])):
		return []
	stem, suffix = os.path.splitext(name)
	if suffix == PYTHON_SUFFIX and stem.strip() and stem not in settings["related_tests_generic_stems"]:
		return [name, stem]
	return [name]


def namePattern(names):
	"""The regex finding any of names as a whole word, or None without names. ValueError for an empty or blank
	name: its alternative would match any text, and every test file would be related."""
	if any(not name.strip() for name in names):
		raise ValueError(f"an empty name among {names!r} can't be looked for")
	if not names:
		return None
	return re.compile(WORD_START + "(?:" + "|".join(re.escape(name) for name in names) + ")" + WORD_END)


def isTestFile(path, patterns, settings):
	"""Whether the repo-relative path is a test file: under the repo's test paths and named like a test."""
	name = os.path.basename(path)
	return branch_change.matchesAny(path, patterns) and any(fnmatch.fnmatchcase(name, glob)
		for glob in settings["related_tests_file_globs"])


def testFiles(root, patterns, settings):
	"""The test files of the working tree (tracked or untracked, still on disk), repo-relative and sorted."""
	listed = branch_change.git(root, "ls-files", "-z").split("\0") + branch_change.untracked(root)
	return sorted({path for path in listed if path and isTestFile(path, patterns, settings)
		and os.path.isfile(os.path.join(root, path))})


def textOf(root, path):
	with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
		return f.read()


def namersOf(root, changed, tests, settings):
	"""{changed path: the other test files whose text names it}, each list in the order of tests (a test file
	naming itself, as its own module text does, is no relation)."""
	patterns = {path: namePattern(namesOf(path, settings)) for path in changed}
	namers = {path: [] for path in changed}
	for test in tests:
		text = textOf(root, test)
		for path, pattern in patterns.items():
			if pattern is not None and path != test and pattern.search(text):
				namers[path].append(test)
	return namers


def unnamedNote(path, settings):
	"""The line of a changed path no test names: the path, and the rule when it has no file name or its suffix names
	no test."""
	if not os.path.basename(path).strip():
		return f"  {path} (a directory git lists whole, such as a nested repository: no file name to look for)"
	suffix = os.path.splitext(path)[1]
	return f"  {path} ({suffix} names no test)" if suffix in settings["related_tests_unnamed_suffixes"] else f"  {path}"


def explanation(changed, namers, tests, settings):
	"""The stderr lines (module doc): who names each changed file, then the changed files no test names."""
	lines, unnamed = [], []
	for path in changed:
		parts = (["a changed test file"] if path in tests else []) + (
			[f"named by {', '.join(namers[path])}"] if namers[path] else [])
		if parts:
			lines.append(f"{path}: {'; '.join(parts)}")
		else:
			unnamed.append(unnamedNote(path, settings))
	return [*lines, f"no test names (only the full run covers these): {len(unnamed)}", *unnamed]


def changeOf(root, base, given, directory):
	"""The changed files: the paths given as repo-relative paths (ValueError outside the repo), else the branch's."""
	if given:
		return sorted({branch_change.repoPath(root, path, directory) for path in given})
	return branch_change.changedPaths(root, base)


def testPatterns(root, base):
	"""The repo's test paths at base; Unusable when it names none."""
	patterns = branch_change.testPatterns(root, base)
	if patterns is None:
		raise branch_change.Unusable(f"no {branch_change.GUARD_PATHS_FILE} at the diff base {base[:12]}: the repo names no "
			"test paths, so the related tests can't be found (run the repo's full test command)")
	if not patterns:
		raise branch_change.Unusable(f"{branch_change.GUARD_PATHS_FILE} at the diff base {base[:12]} names no tests: the "
			"related tests can't be found (run the repo's full test command)")
	return patterns


def commandDirectory(root, given, directory):
	"""--relative-to as a repo-relative directory, None for the repo root itself; ValueError when it is outside the
	repo or no directory."""
	relative = branch_change.repoPath(root, given, directory)
	if not os.path.isdir(os.path.join(root, relative)):
		raise ValueError(f"--relative-to {given}: no such directory in the repo {root}")
	return None if relative == os.curdir else relative


def splitByDirectory(related, commandDir):
	"""(the related test files under commandDir, relative to it; the ones outside it, repo-relative)."""
	prefix = commandDir + "/"
	return ([path[len(prefix):] for path in related if path.startswith(prefix)],
		[path for path in related if not path.startswith(prefix)])


def main(argv, directory=None):
	parser = argparse.ArgumentParser(description="Print the test files whose text names a changed file.")
	parser.add_argument("--relative-to", metavar="DIR", help="print the paths relative to this directory of the repo "
		"(where its test command runs); related test files outside it go to stderr")
	parser.add_argument("paths", nargs="*", help="the changed files (default: the branch's change against its base)")
	args = parser.parse_args(argv)
	directory = directory or os.getcwd()
	try:
		settings = homeconfig.load("hooks")
		root = branch_change.checkoutRoot(directory)
		base = branch_change.diffBase(root)
		patterns = testPatterns(root, base)
		try:
			changed = changeOf(root, base, args.paths, directory)
			commandDir = commandDirectory(root, args.relative_to, directory) if args.relative_to is not None else None
		except ValueError as error:
			parser.error(str(error))
		tests = testFiles(root, patterns, settings)
		namers = namersOf(root, changed, tests, settings)
	except (branch_change.Unusable, homeconfig.ConfigError, OSError, subprocess.CalledProcessError) as error:
		print(f"{NAME}: {error}", file=sys.stderr)
		return 1
	if not changed:
		print(f"{NAME}: no changed files against the diff base {base[:12]}: nothing to relate", file=sys.stderr)
		return 1
	related = sorted({test for path in changed for test in namers[path]} | {path for path in changed if path in tests})
	print(f"{NAME}: base {base[:12]}, {len(changed)} changed file(s), {len(related)} related test file(s)", file=sys.stderr)
	print("\n".join(explanation(changed, namers, tests, settings)), file=sys.stderr)
	if not related:
		print(f"{NAME}: no test names the changed files: give the test paths yourself, or run the full test command",
			file=sys.stderr)
		return 1
	if commandDir is None:
		print("\n".join(related))
		return 0
	inside, outside = splitByDirectory(related, commandDir)
	print("\n".join([f"outside {commandDir}: run with their own command: {len(outside)}", *(f"  {path}" for path in outside)]),
		file=sys.stderr)
	if inside:
		print("\n".join(inside))
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
