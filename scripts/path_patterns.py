"""How a guard-paths.json entry or a quality-gates exclude pattern matches a repo-relative path: the one rule of the
quality gates and agent-guard (through hooks/lib/qg_common.py) and of the session tools that read a branch's
change (suite-log.py, removed-table.py; related-tests, the Rust binary, mirrors it in hooks/lib/related-tests-core): in scripts/ because hooks and sandboxed sessions both
use it; standard library only.
"""
import re


def isGlob(pattern):
	"""Whether a guard-paths or exclude entry is a glob (pathMatches)."""
	return "*" in pattern or "?" in pattern


def globRegex(pattern):
	"""The regex of a glob entry (pathMatches): anchored at both ends, or only at the start for a directory glob
	(a trailing "/"), which then matches every path below a directory the glob names."""
	out, i = "", 0
	while i < len(pattern):
		if pattern.startswith("**/", i):
			out += "(?:.*/)?"
			i += 3
		elif pattern.startswith("**", i):
			out += ".*"
			i += 2
		elif pattern[i] == "*":
			out += "[^/]*"
			i += 1
		elif pattern[i] == "?":
			out += "[^/]"
			i += 1
		else:
			out += re.escape(pattern[i])
			i += 1
	return re.compile(out if pattern.endswith("/") else out + r"\Z")


def pathMatches(path, pattern):
	"""The one rule for guard-paths.json entries and quality-gates exclude patterns (repo-relative, "/"-separated).
	A glob (with * or ?): `*` and `?` stay within one path segment, `**/` is any number of directories (none
	included, so `**/test_*.py` matches `test_a.py` at the root too), `**` elsewhere anything; it matches the whole
	path, or with a trailing "/" every path below a directory it matches. Otherwise "dir/" is a directory prefix,
	and a bare entry is the path itself or a directory prefix."""
	if isGlob(pattern):
		return globRegex(pattern).match(path) is not None
	if pattern.endswith("/"):
		return path.startswith(pattern)
	return path == pattern or path.startswith(pattern + "/")


def matchesAny(path, patterns):
	return any(pathMatches(path, pattern) for pattern in patterns)
