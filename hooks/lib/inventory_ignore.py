"""git's ignore rules for the config inventory, pure. The tool reads each directory's ignore file and passes its rules in
(patternsOf) and says whether a path is a directory (isDirAt); the decision is git's: each path level in turn, the
ignore file of every directory above it, a deeper file over a shallower one, and the last matching line of a file
winning. `!` re-includes; a trailing `/` matches directories only; a pattern with a `/` (leading or inside) is anchored
to its file's directory, one without matches the name at any depth; `*` and `?` never match a `/`, `**` does. A
directory that ends up ignored ignores everything under it (git doesn't look inside, so a `!` below can't re-include)."""
import re


def ignoreRule(line):
	"""One ignore line as (negated, directory only, anchored, glob), None for a blank line or a comment."""
	line = line.rstrip()
	if not line or line.startswith("#"):
		return None
	negated = line.startswith("!")
	body = line[1:] if negated else line
	dirOnly = body.endswith("/")
	body = body.rstrip("/")
	anchored = "/" in body
	body = body.lstrip("/")
	return (negated, dirOnly, anchored, body) if body else None


def ignoreRulesOf(lines):
	"""The rules of one ignore file's lines, in file order."""
	return [rule for rule in map(ignoreRule, lines) if rule]


def globMatch(glob, path):
	"""Whether a glob matches path: `*` and `?` stay within one segment, `**` crosses segments, [...] is a character
	class (fnmatch's `*` would match across `/`, so `/*` would ignore every nested path)."""
	out, i = [], 0
	while i < len(glob):
		if glob.startswith("**", i):
			out.append(".*")
			i += 2
		elif glob[i] == "*":
			out.append("[^/]*")
			i += 1
		elif glob[i] == "?":
			out.append("[^/]")
			i += 1
		elif glob[i] == "[" and "]" in glob[i + 1 :]:
			end = glob.index("]", i + 1)
			out.append("[" + glob[i + 1 : end].replace("!", "^", 1) + "]")
			i = end + 1
		else:
			out.append(re.escape(glob[i]))
			i += 1
	return re.fullmatch("".join(out), path) is not None


def ignoredAt(patternsOf, parts, isDir):
	"""The decision for one path (its parent directories not ignored): the last matching rule, deepest file last."""
	ignored = False
	for depth in range(len(parts)):
		sub = "/".join(parts[depth:])
		for negated, dirOnly, anchored, body in patternsOf("/".join(parts[:depth]) or "."):
			if dirOnly and not isDir:
				continue
			if globMatch(body, sub if anchored else parts[-1]):
				ignored = not negated
	return ignored


def ignoredPath(patternsOf, rel, isDirAt):
	"""Whether git would ignore rel; patternsOf(directory) gives that directory's rules, isDirAt(path) whether it is a directory."""
	parts = [p for p in rel.split("/") if p not in ("", ".")]
	for level in range(1, len(parts) + 1):
		isDir = level < len(parts) or isDirAt("/".join(parts))
		if ignoredAt(patternsOf, parts[:level], isDir):
			return True
	return False
