"""Decides whether a path is a Claude Code sandbox placeholder (agent-guard, the gates, suite-log.py,
clean_worktree.py): in scripts/ because hooks and sandboxed sessions both run it; standard library only.

Claude Code's Bash sandbox holds a write denial on a protected path that doesn't exist yet by creating a
0-byte read-only file there, and leaves it behind when a session is killed. The docs give no marker beyond
"0-byte" and "read-only", and the list of protected names differs between Claude Code versions, so the rule is by
traits only, never by name or place.

isPlaceholder(path) -> bool: true for a path that exists and is either
  - a regular file (not a symlink), size 0, with no write permission bit, or
  - a special file (device, fifo, socket): neither regular file, directory nor symlink.
Everything else is false: a writable empty file, a read-only file with content, a directory, a symlink, a
missing path, a path that can't be read (the caller then treats it as a change, the safe direction).
path is a str or os.PathLike; a relative path is relative to the working directory.
Callers decide only about untracked paths: a tracked path is never a placeholder.
Reads: os.lstat only (never opens, never changes the file). Fails: never raises for a file-system error.

Command line: `python3 sandbox_placeholder.py`
reads NUL-separated paths on stdin and prints each one that is not a placeholder, one per line; exit 0.
"""
import os
import stat
import sys

WRITE_BITS = 0o222


def isPlaceholder(path):
	try:
		info = os.lstat(path)
	except OSError:
		return False
	mode = info.st_mode
	if stat.S_ISREG(mode):
		return info.st_size == 0 and mode & WRITE_BITS == 0
	return not (stat.S_ISDIR(mode) or stat.S_ISLNK(mode))


def notPlaceholders(paths):
	"""The paths of `paths` that are not placeholders, in order."""
	return [p for p in paths if not isPlaceholder(p)]


def main(stdin=None, stdout=None):
	"""The command line (module doc): stdin is a binary stream, stdout a text stream."""
	stdin = stdin or sys.stdin.buffer
	stdout = stdout or sys.stdout
	paths = [os.fsdecode(p) for p in stdin.read().split(b"\0") if p]
	for path in notPlaceholders(paths):
		stdout.write(path + "\n")


if __name__ == "__main__":
	main()
