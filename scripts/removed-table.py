#!/usr/bin/env python3
"""The skeleton of a branch's removed-behaviour table (a session tool: an agent runs it in any repo as
`python3 ~/.claude/scripts/removed-table.py`, its entry point; SKILL.md section 3): one row per stretch of lines the branch
removes or replaces, so no removed stretch is left out of the table by oversight. It says where to look; what the
lines did, and the rest of the row, is the author's to write.

Imports only the standard library, config/ (homeconfig) and the home's scripts/ (branch_change.py: the branch's
diff base, untracked files and test paths, the one copy agent-common's tools use too), never hooks/ (a sandboxed
session can't read it) nor another skill's files. branch_change.py says which of its rules mirror
hooks/lib/qg_common.py; a test (not included in the public version) runs this tool's and the gates' on the same repos and
patterns, so a mirror can't drift silently.

Usage: removed-table.py [--tests] [<path>...]   (from anywhere inside the checkout)
  The change: the working tree (uncommitted and untracked files included) against the branch's diff base
  (the merge-base of HEAD with the recorded target branch, the base the quality gates use except while a merge is in
  progress, when theirs is the one the merge commit will have), narrowed to the files and directories given
  (absolute, or relative to the working directory). The repo's test paths (.claude/guard-paths.json "tests" as
  committed at the base) are left out, since the table is about behaviour; --tests includes them.
Output (stdout; nothing is written anywhere):
  The table, in the columns of skill refactor section 3:
    | Behaviour | Why removed or changed | Who owns it now | Locking test |
    | <base path>:<first removed line number> -<removed>/+<added>: <first non-blank removed line> |  |  |  |
  one row per stretch that removes or replaces lines (a hunk of `git diff -U0`), the removed line with its spaces
  folded, cut to home.json hooks removed_table_line_max_chars and its `|` escaped. A stretch that only adds lines
  removes nothing and gets no row; neither does a new file. A deleted file is one row of all its lines; a renamed
  file's rows name its path at the base. A binary file that changed or was deleted can't be compared line by line:
  it gets a row saying so, never silence.
  Then a blank line, `removed per file:` and one line per changed file, sorted by path: its count of removed
  stretches and removed lines (`new file`, `binary, not compared`), where the reviewer starts; and the number of
  files left out as test paths, when there are any.
Exit 0 printed; 1 the change can't be read (not a git checkout, no diff base, git can't compare a file: its message
names the file), nothing printed on stdout; 2 usage (a path outside the repo).
Fails: closed — a file it can't compare is a row or an error, never a table with a file left out.
"""

import argparse
import dataclasses
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "config"))
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # branch_change
import homeconfig  # noqa: E402
from branch_change import (  # noqa: E402,F401  (the branch's change, as agent-common's tools read it)
	Unusable, checkoutRoot, diffBase, git, globRegex, matchesAny, pathMatches, repoPath, testPatterns, untracked,
)

NAME = "removed-table"
HEADER = ["| Behaviour | Why removed or changed | Who owns it now | Locking test |", "|---|---|---|---|"]
EMPTY_CELLS = " |  |  |  |"
FILE_START = "diff --git "
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
RENAME_FROM, RENAME_TO = "rename from ", "rename to "
BINARY_MARKS = ("Binary files ", "GIT binary patch")
CUT_MARK = "..."
SIDE_PREFIX = "a/"  # as long as "b/": the prefixes DIFF_FORMAT asks for
# What `git diff` prints, fixed here and never left to diff.* settings: no context and no joined hunks (one hunk per
# stretch), the a/ and b/ prefixes, no colour, no external diff or textconv program, paths from the repo root,
# submodules as one line, renames followed at git's default similarity, the default algorithm and heuristic.
DIFF_FORMAT = ("-U0", "--inter-hunk-context=0", f"--src-prefix={SIDE_PREFIX}", "--dst-prefix=b/", "--no-color",
	"--no-ext-diff", "--no-textconv", "--no-relative", "--submodule=short", "--ignore-submodules=none", "-M",
	"--diff-algorithm=myers", "--indent-heuristic")
C_ESCAPES = {"a": 7, "b": 8, "f": 12, "n": 10, "r": 13, "t": 9, "v": 11, "\\": 92, '"': 34}


@dataclasses.dataclass
class Stretch:
	"""A run of base lines the change removes or replaces: its first line's number, the counts, and the first
	non-blank removed line with its spaces folded ('' when every removed line is blank)."""
	line: int
	removed: int
	added: int
	first: str = ""


@dataclasses.dataclass
class FileChange:
	"""One changed file: its path at the base and now (equal unless renamed), whether it is new or deleted, whether
	git treats it as binary, and its removed stretches."""
	basePath: str
	path: str
	kind: str = "changed"  # "changed", "new" or "deleted"
	binary: bool = False
	stretches: list = dataclasses.field(default_factory=list)


def diffText(root, base, narrowed):
	"""`git diff -U0` of the working tree against base for the narrowed paths (all when empty), renames followed;
	bytes that aren't UTF-8 become the replacement character. Every option the parsing below relies on is given
	(DIFF_FORMAT), so the user's and the repo's diff settings change nothing."""
	text = git(root, "-c", "core.quotePath=false", "diff", *DIFF_FORMAT, base, "--",
		*(f":(literal){path}" for path in narrowed))
	return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def fileBlocks(text):
	"""The lines of each file's part of a diff. No line of a hunk starts with FILE_START: each starts with -, + or \\."""
	blocks = []
	for line in text.split("\n"):
		if line.startswith(FILE_START):
			blocks.append([line])
		elif blocks:
			blocks[-1].append(line)
	return blocks


def unquoted(text):
	"""A path as git prints it in a diff header, decoded: git puts a path holding a control character, a double
	quote or a backslash in double quotes with C escapes (\\t, \\", \\\\, \\ooo octal); any other path is as it is."""
	if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
		return text
	inner, decoded, at = text[1:-1], bytearray(), 0
	while at < len(inner):
		if inner[at] != "\\":
			decoded += inner[at].encode("utf-8")
			at += 1
		elif inner[at + 1] in C_ESCAPES:
			decoded.append(C_ESCAPES[inner[at + 1]])
			at += 2
		else:
			decoded.append(int(inner[at + 1:at + 4], 8))
			at += 4
	return decoded.decode("utf-8", "replace")


def headerPaths(header):
	"""(path at the base, path now) from a file's header lines: its rename lines, else the `diff --git a/<path>
	b/<path>` line, whose two halves name the same path; ValueError when they don't."""
	renamedFrom = next((line[len(RENAME_FROM):] for line in header if line.startswith(RENAME_FROM)), None)
	renamedTo = next((line[len(RENAME_TO):] for line in header if line.startswith(RENAME_TO)), None)
	if renamedFrom is not None and renamedTo is not None:
		return unquoted(renamedFrom), unquoted(renamedTo)
	sides = header[0][len(FILE_START):]
	middle = (len(sides) - 1) // 2
	basePath, path = unquoted(sides[:middle])[len(SIDE_PREFIX):], unquoted(sides[middle + 1:])[len(SIDE_PREFIX):]
	if basePath != path:
		raise ValueError(f"can't read the paths of `{header[0]}`")
	return basePath, path


def stretchesOf(hunkLines):
	"""The removed stretches of a file's hunk lines: one per hunk that removes lines."""
	stretches, current = [], None
	for line in hunkLines:
		hunk = HUNK.match(line)
		if hunk:
			removed = int(hunk.group(2) or "1")
			current = Stretch(int(hunk.group(1)), removed, int(hunk.group(3) or "1")) if removed else None
			if current:
				stretches.append(current)
		elif current and not current.first and line.startswith("-"):
			current.first = " ".join(line[1:].split())
	return stretches


def fileChange(block):
	"""The FileChange of one file's diff lines (fileBlocks)."""
	firstHunk = next((i for i, line in enumerate(block) if HUNK.match(line)), len(block))
	header = block[:firstHunk]
	basePath, path = headerPaths(header)
	kind = ("new" if any(line.startswith("new file mode ") for line in header)
		else "deleted" if any(line.startswith("deleted file mode ") for line in header) else "changed")
	return FileChange(basePath, path, kind, any(line.startswith(BINARY_MARKS) for line in header),
		stretchesOf(block[firstHunk:]))


def isUnder(path, narrowed):
	return not narrowed or any(path == entry or path.startswith(entry + "/") for entry in narrowed)


def branchChanges(root, base, narrowed):
	"""Every changed file of the branch within narrowed, sorted by its base path: git's diff, then the untracked
	files as new ones."""
	changes = [fileChange(block) for block in fileBlocks(diffText(root, base, narrowed))]
	changes += [FileChange(path, path, "new") for path in untracked(root) if isUnder(path, narrowed)]
	return sorted(changes, key=lambda change: change.basePath)


def isTestChange(change, patterns):
	return matchesAny(change.basePath, patterns) or matchesAny(change.path, patterns)


def shownLine(first, maxChars):
	"""A stretch's first removed line as its row shows it: cut to maxChars, or the note for blank lines."""
	if not first:
		return "(blank lines)"
	return first if len(first) <= maxChars else first[:maxChars - len(CUT_MARK)] + CUT_MARK


def row(behaviour):
	"""A table row whose first cell is behaviour, the author's three cells empty. A backslash is escaped first, then
	a `|`: escaping only the pipe would turn a `\\|` already in the text into an escaped backslash and a bare pipe."""
	return "| " + behaviour.replace("\\", "\\\\").replace("|", "\\|") + EMPTY_CELLS


def rowsOf(change, maxChars):
	"""The rows of one changed file (module doc)."""
	if change.kind == "new":
		return []
	if change.binary:
		return [row(f"{change.basePath} (binary file {change.kind}: not compared)")]
	# nosemgrep: string-concat-in-list — adjacent f-strings intentionally form one row message.
	return [row(f"{change.basePath}:{stretch.line} -{stretch.removed}/+{stretch.added}: "
		f"{shownLine(stretch.first, maxChars)}") for stretch in change.stretches]


def fileLine(change):
	"""The `removed per file` line of one changed file."""
	name = change.basePath if change.basePath == change.path else f"{change.basePath} -> {change.path}"
	if change.kind == "new":
		return f"{name}: new file"
	prefix = "deleted, " if change.kind == "deleted" else ""
	if change.binary:
		return f"{name}: {prefix}binary, not compared"
	removedLines = sum(stretch.removed for stretch in change.stretches)
	return f"{name}: {prefix}{len(change.stretches)} stretch(es), {removedLines} line(s) removed"


def skeleton(changes, leftOutCount, maxChars):
	"""The output lines (module doc): the table, then the per-file counts."""
	lines = [*HEADER, *(line for change in changes for line in rowsOf(change, maxChars)), "", "removed per file:"]
	lines += [fileLine(change) for change in changes] or ["no changed files"]
	if leftOutCount:
		lines.append(f"left out as test paths (--tests includes them): {leftOutCount} file(s)")
	return lines


def main(argv, directory=None):
	parser = argparse.ArgumentParser(description="Print the skeleton of a branch's removed-behaviour table.")
	parser.add_argument("--tests", action="store_true", help="include the repo's test paths (left out by default)")
	parser.add_argument("paths", nargs="*", help="files or directories to narrow the change to")
	args = parser.parse_args(argv)
	directory = directory or os.getcwd()
	try:
		maxChars = homeconfig.load("hooks")["removed_table_line_max_chars"]
		root = checkoutRoot(directory)
		base = diffBase(root)
		try:
			narrowed = [repoPath(root, path, directory) for path in args.paths]
		except ValueError as error:
			parser.error(str(error))
		patterns = [] if args.tests else testPatterns(root, base) or []
		changes = branchChanges(root, base, narrowed)
	except subprocess.CalledProcessError as error:
		print(f"{NAME}: git can't compare the change: {error.stderr.decode('utf-8', 'replace').strip()}", file=sys.stderr)
		return 1
	except (Unusable, homeconfig.ConfigError, OSError, ValueError) as error:
		print(f"{NAME}: {error}", file=sys.stderr)
		return 1
	kept = [change for change in changes if not isTestChange(change, patterns)]
	print("\n".join(skeleton(kept, len(changes) - len(kept), maxChars)))
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
