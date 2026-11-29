"""Decides whether a worktree has nothing uncommitted: the one clean rule (skills/feature-flow/merge-origin.sh and
skills/finish-worktree/finish-worktree.sh through the command line, hooks/worker/auto-merge.py through leftovers).
In scripts/ because hooks and sandboxed sessions
both run it; standard library and sandbox_placeholder (beside it) only.

A worktree is clean when `git status --porcelain=v1 -z --untracked-files=all` lists nothing but untracked paths that
are either
  - a PR description: a file at the worktree's root named PR_DESCRIPTION<anything>.md, where <anything> holds only
    the characters git prints without quoting (printable ASCII except space, double quote and backslash; never "/"), or
  - a sandbox placeholder (sandbox_placeholder.isPlaceholder, the one rule for those).
Every tracked change, and every other untracked path, makes it not clean. Ignored files are not listed by git and
don't count.

How it reads: git's output as bytes, split at NUL, never line by line and never decoded, so a name holding a newline,
a quote, a space, " -> " or bytes that aren't UTF-8 is the one path it is. A rename or copy entry is followed by its
source path, which is taken with it and never read as an entry. Anything else than that form (no final NUL, a record
too short, an unknown status, a rename without its source) is not guessed at: the answer is "can't tell".
Git exits 0 for a directory it can't open (mode 000, or readable but not searchable), printing a warning on stderr and
leaving everything inside out of the listing, so the exit code doesn't say the listing is complete. Hence: anything
either git call writes on stderr, with exit 0, is "can't tell" and its first line is the reason (so such a worktree is
exit 2 even when it also holds a leftover). A git-ignored directory is never opened by git, so an ignored unreadable
directory prints nothing and is clean like any ignored file.
Reads: `git rev-parse --show-toplevel` and `git status` in the worktree, both with the repository's hooks switched off
(core.hooksPath=/dev/null) and GIT_OPTIONAL_LOCKS=0 (status never rewrites the index); os.lstat (through
isPlaceholder). Writes: nothing.

pathLeftovers(worktree, paths) -> [str]: the same reading for chosen paths, ignored files included (the worker start
guard, hooks/lib/launch_guard.py; no command line).

leftovers(worktree) -> [str]: one line per entry that makes the worktree not clean, in git's order ("XY path", a
rename as "XY source -> path"); [] is clean. The lines are for people only: every byte outside printable ASCII, and
the backslash, is written as an escape (\\x0a, \\\\), so one entry is always one line; nothing parses them.
worktree is any directory inside the worktree (str, bytes or os.PathLike); the whole worktree is judged.
Raises Undecidable when git can't be run, fails, or prints something outside the form above.

Command line: `python3 clean_worktree.py <worktree>`. The worktree is always the one argument, never the working
directory, so a caller that holds a path (`git -C "${path}"` style) and one that stands inside the worktree call it
the same way; an empty argument is refused (git would read it as the working directory).
Exit 0: clean, nothing printed. Exit 1: not clean, leftovers' lines on stdout. Exit 2: can't tell or can't run, the
reason on stderr: Undecidable, any other argument count, an empty argument, and every other error once this file has
started (sandbox_placeholder missing beside it or failing to load, which is why it is imported inside leftovers; any
exception while judging or printing). So exit 1 is given only by a finished judgment, with one exception this file
can't cover: when Python can't compile this file itself (a syntax error in it) Python exits 1 before any line here
runs, and a caller then reports "not clean" with nothing listed; still a refusal.
A caller continues on 0 only, and treats every code other than 0 and 1 (2, or what the shell or Python gives when this
file is missing or can't be started) as a refusal naming this file.
"""
import os
import re
import subprocess
import sys

CLEAN, NOT_CLEAN, CANNOT_TELL = 0, 1, 2
STATUS_LETTERS = b" MTADRCU?!"  # git status --porcelain=v1: what either column of XY can hold
RENAME_LETTERS = b"RC"  # an entry with one of these in XY is followed by its source path
UNTRACKED = b"??"
IGNORED = b"!!"
# "!", "#" to ".", "0" to "[", "]" to "~": printable ASCII without space, double quote, "/" and backslash
PR_DESCRIPTION = re.compile(rb"PR_DESCRIPTION[!#-.0-\[\]-~]*\.md")
# shown(): the bytes written as they are (printable ASCII), and the one of them that isn't
PLAIN_FIRST, PLAIN_LAST, BACKSLASH = ord(" "), ord("~"), ord("\\")
# git status may rewrite the index, which runs the repository's post-index-change hook; auto-merge.py judges outside
# the sandbox, where no hook of the repository may run (as its own git calls do)
NO_HOOKS = "core.hooksPath=/dev/null"
# and `git status` takes the index lock to refresh the index: with this it never writes (git's own variable)
NO_LOCKS = {"GIT_OPTIONAL_LOCKS": "0"}


class Undecidable(Exception):
	"""Whether the worktree is clean can't be told (module doc); the caller refuses."""


def shown(raw):
	"""raw (bytes) for a person to read, on one line (module doc)."""
	return "".join(chr(b) if PLAIN_FIRST <= b <= PLAIN_LAST and b != BACKSLASH else
		("\\\\" if b == BACKSLASH else f"\\x{b:02x}") for b in raw)


def git(directory, *args):
	"""stdout (bytes) of git in directory; Undecidable when it can't be run, exits non-zero or writes anything on stderr."""
	try:
		result = subprocess.run(["git", "-C", directory, "-c", NO_HOOKS, *args], capture_output=True,
			env={**os.environ, **NO_LOCKS})
	except OSError as error:
		raise Undecidable(f"git can't be run: {error}") from error
	firstLine = shown(result.stderr.strip().split(b"\n")[0])
	if result.returncode != 0:
		raise Undecidable(f"git {args[0]} failed (exit {result.returncode}): {firstLine}")
	if result.stderr.strip():
		# git exits 0 with a warning for a directory it can't open and leaves its content out of its output
		raise Undecidable(f"git {args[0]} said something, so its output may be incomplete: {firstLine}")
	return result.stdout


def records(raw):
	"""[(XY, path, source or None)] of `git status --porcelain=v1 -z` output, all bytes; Undecidable when raw is not
	in that form."""
	if not raw:
		return []
	if not raw.endswith(b"\0"):
		raise Undecidable("git status output doesn't end with NUL (cut short?)")
	fields = raw[:-1].split(b"\0")
	found = []
	i = 0
	while i < len(fields):
		field = fields[i]
		i += 1
		if len(field) < 4 or field[2] != ord(" ") or field[0] not in STATUS_LETTERS or field[1] not in STATUS_LETTERS:
			raise Undecidable(f"unexpected git status record: {shown(field)}")
		source = None
		if field[0] in RENAME_LETTERS or field[1] in RENAME_LETTERS:
			if i >= len(fields) or not fields[i]:
				raise Undecidable(f"git status rename record without its source: {shown(field)}")
			source = fields[i]
			i += 1
		found.append((field[:2], field[3:], source))
	return found


def isPrDescription(path):
	"""Whether path (bytes, relative to the worktree's root) is a PR description's name (module doc)."""
	return PR_DESCRIPTION.fullmatch(path) is not None


def leftovers(worktree):
	from sandbox_placeholder import isPlaceholder  # here, not at the top: the command line answers 2 when it fails
	top = git(os.fspath(worktree), "rev-parse", "--show-toplevel")
	if len(top) < 2 or not top.endswith(b"\n"):
		raise Undecidable(f"unexpected git rev-parse output: {shown(top)}")
	root = top[:-1]
	lines = []
	for code, path, source in records(git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")):
		if code == UNTRACKED and (isPrDescription(path) or isPlaceholder(os.fsdecode(os.path.join(root, path)))):
			continue
		where = shown(path) if source is None else f"{shown(source)} -> {shown(path)}"
		lines.append(f"{code.decode('ascii')} {where}")
	return lines


def pathLeftovers(worktree, paths):
	"""[str]: one line per uncommitted entry of the worktree under `paths` (relative to its root; a trailing "/" is
	dropped, so a file or a symlink of that name is listed too), in git's order, in leftovers' form ("XY path"); []
	when there is none. Unlike leftovers it also lists ignored entries ("!!": a git-ignored settings.local.json is the
	case it is for), exempts no PR description, and exempts a placeholder (untracked or ignored) only. Committed and
	unchanged files are not listed. Raises Undecidable as leftovers does. Reads as leftovers does, plus --no-renames
	and a literal pathspec per path."""
	from sandbox_placeholder import isPlaceholder
	top = git(os.fspath(worktree), "rev-parse", "--show-toplevel")
	if len(top) < 2 or not top.endswith(b"\n"):
		raise Undecidable(f"unexpected git rev-parse output: {shown(top)}")
	root = top[:-1]
	specs = [":(literal)" + path.rstrip("/") for path in paths]
	lines = []
	for code, path, _source in records(git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored",
			"--no-renames", "--", *specs)):
		if code in (UNTRACKED, IGNORED) and isPlaceholder(os.fsdecode(os.path.join(root, path))):
			continue
		lines.append(f"{code.decode('ascii')} {shown(path)}")
	return lines


def main(argv=None, stdout=None, stderr=None):
	"""The command line (module doc); the exit code."""
	argv = sys.argv[1:] if argv is None else argv
	stdout = stdout or sys.stdout
	stderr = stderr or sys.stderr
	if len(argv) != 1 or not argv[0]:
		stderr.write("usage: python3 clean_worktree.py <worktree>\n")
		return CANNOT_TELL
	try:
		lines = leftovers(argv[0])
		stdout.write("".join(line + "\n" for line in lines))
	except Undecidable as error:
		stderr.write(f"clean_worktree: can't tell: {error}\n")
		return CANNOT_TELL
	except BaseException as error:  # noqa: BLE001  (module doc: whatever stopped it, the answer is never "not clean")
		stderr.write(f"clean_worktree: can't run: {type(error).__name__}: {error}\n")
		return CANNOT_TELL
	return NOT_CLEAN if lines else CLEAN


if __name__ == "__main__":
	sys.exit(main())
