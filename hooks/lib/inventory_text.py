"""The text side of the config inventory, pure: text files (shell, TypeScript, markdown, mod JSON, settings JSON) and the
JSON documents of the home come in as strings and parsed data, the findings go to the Scope. The reads stay in the tool.
Python files are in inventory_python; the per-file dispatch is in inventory_scan."""
import fnmatch
import json
import posixpath
import re

from inventory_entries import SELF_TEST, SHELL_BUILTINS, SNAPSHOT
from inventory_refs import checkRef

# Numbers too common to mean "a copy of a setting": small ints and unit conversions.
SMALL_INT = 100
UNIT_CONSTANTS = {60, 100, 1000, 1024, 3600, 86400}
# Settings-like JSON names: a whole literal name, not an f-string fragment.
JSON_NAME_RE = re.compile(r"(?:^|[/\\])([\w.-]+\.json)$")
HOME_PATH_RE = re.compile(r"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/[\w./-]*)?")
SHELL_ENV_READ = re.compile(r"\$\{?([A-Z][A-Z0-9_]+)")
SHELL_ENV_SET = re.compile(r"(?:^|[\s;])(?:export\s+|unset\s+)?([A-Z][A-Z0-9_]+)=|(?:^|[\s;])unset\s+([A-Z][A-Z0-9_]+)")
SHELL_FALLBACK = re.compile(r"\$\{([A-Z][A-Z0-9_]+):?-([^}]*)\}")
TS_ENV = re.compile(r"process\.env(?:\.([A-Z][A-Z0-9_]+)|\[\s*['\"]([A-Z][A-Z0-9_]+)['\"]\s*\])")
# A mod's engine API: $.env.get('X') reads, $.env.set('X', ...) sets the Claude Code process's variable.
TS_ENGINE_ENV = re.compile(r"\$\.env\.(get|set)\(\s*['\"]([A-Z][A-Z0-9_]+)['\"]")
NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])")
PLACEHOLDER_CHARS = set("<>{}*?$[]")
MD_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
INLINE_CODE = re.compile(r"`([^`\n]+)`")
PATH_WORD = re.compile(r"[\w./<>{}*?$\[\]-]+")
BARE_NAME = re.compile(r"[\w.-]+\.(?:md|py|sh|json|ts|tsx)")
LINE_SUFFIX = re.compile(r":\d+(?::\d+)?$")
FENCE = ("```", "~~~")
TS_IMPORT = re.compile(r"""(?:\bfrom\s+|\bimport\s*\(?\s*|\brequire\(\s*)['"](\.{1,2}/[^'"]+)['"]""")
TS_EXTS = ("", ".ts", ".tsx", ".d.ts", ".js", "/index.ts", "/index.tsx", "/index.d.ts")
SH_ASSIGN = re.compile(r"^\s*(?:(?:local|readonly|export|declare)\s+)?([A-Za-z_]\w*)=(.*?);?\s*$")
SH_SELF = re.compile(r"\$(?:0\b|\{0\}|\{BASH_SOURCE(?:\[0\])?\}|BASH_SOURCE\b)")
SH_DIRNAME_OF = re.compile(r"""^"?\$\(dirname\s+"?\$\{?(\w+)\}?"?\)"?$""")
# nosemgrep: regex_dos — slash delimiters separate path segments; the exact pattern was timed with 100k adversarial segments.
SH_JOIN_OF = re.compile(r"""^"?\$\{?(\w+)\}?((?:/[\w.-]*)+)"?$""")
SH_VAR_PATH = re.compile(r"\$(?:\{(\w+)\}|(\w+))((?:/[\w.-]*)+)")
SH_SELF_PATH = re.compile(r"""\$\(dirname\s+"?(?:\$\(readlink\s+-f\s+"?)?\$(?:0|\{0\}|\{BASH_SOURCE(?:\[0\])?\})"?\)?"?\)((?:/[\w.-]+)+)""")


def homeRefPattern(home):
	"""~/.claude/<p>, $HOME/.claude/<p>, ${HOME}/.claude/<p> and the literal home directory (home) with .claude/<p>."""
	prefixes = [r"~", r"\$HOME", r"\$\{HOME\}"]
	if home not in ("", "/", "~"):
		prefixes.append(re.escape(home))
	return re.compile(r"(?<![\w$~])(?:" + "|".join(prefixes) + r")/\.claude(?:/([\w./-]*))?")


def jsonNames(text):
	"""Settings-like JSON names in a string or line: whole literal names, not f-string fragments."""
	names = []
	for token in re.findall(r"[\w./\\-]+\.json\b", text):
		match = JSON_NAME_RE.search(token)
		if match and not match.group(1).startswith((".", "-")):
			names.append(match.group(1))
	return names


def placeholderPrefix(path):
	"""The segments before the first one holding a placeholder (<x>, {x}, *, ?, $x); None when that is the
	first segment."""
	kept = []
	for segment in path.split("/"):
		if PLACEHOLDER_CHARS.intersection(segment):
			return "/".join(kept) or None
		kept.append(segment)
	return path


def jsonStrings(node, key=""):
	"""(key, string) for every string value in a JSON document; a list's items carry the list's key."""
	if isinstance(node, dict):
		for k, v in node.items():
			yield from jsonStrings(v, k)
	elif isinstance(node, list):
		for v in node:
			yield from jsonStrings(v, key)
	elif isinstance(node, str):
		yield key, node


def lineOf(text, value):
	index = text.find(json.dumps(value)[1:-1])
	return text.count("\n", 0, index) + 1 if index >= 0 else 0


def meaningful(value):
	if isinstance(value, float) and value.is_integer():
		value = int(value)
	if isinstance(value, int):
		return abs(value) >= SMALL_INT and value not in UNIT_CONSTANTS
	return value not in (0.0, 0.5, 1.0)


def numberDefaults(documents):
	"""value -> sorted 'file:key.path' for every meaningful number in the (where, parsed document) pairs."""
	values = {}
	for where, data in documents:
		numbersIn(values, data, where)
	return {v: sorted(w) for v, w in values.items() if meaningful(v)}


def numbersIn(values, node, where):
	if isinstance(node, bool):
		return
	if isinstance(node, (int, float)):
		values.setdefault(node, set()).add(where)
	elif isinstance(node, dict):
		for k, v in node.items():
			numbersIn(values, v, f"{where}.{k}" if not where.endswith(":") else f"{where}{k}")
	elif isinstance(node, list):
		for i, v in enumerate(node):
			numbersIn(values, v, f"{where}[{i}]")


def keyNames(documents):
	"""Every key name in the parsed documents, "_comment" aside."""
	keys = set()
	for document in documents:
		collectKeys(keys, document)
	return keys - {"_comment"}


def collectKeys(keys, node):
	if isinstance(node, dict):
		for k, v in node.items():
			keys.add(k)
			collectKeys(keys, v)
	elif isinstance(node, list):
		for v in node:
			collectKeys(keys, v)


def jsonName(scope, rel, name):
	scope.add("config_ref" if name in scope.configNames else "state_ref", rel, name)


def stringRefs(scope, rel, value):
	"""Home paths and settings names in a string literal or a text line."""
	for match in HOME_PATH_RE.findall(value):
		scope.add("home_path", rel, match.rstrip("/."))
	for name in jsonNames(value):
		jsonName(scope, rel, name)


def frontmatter(scope, rel, text):
	"""Numbers in a markdown frontmatter block (the first lines between --- lines)."""
	if not text.startswith("---\n"):
		return
	end = text.find("\n---", 4)
	if end < 0:
		return
	for lineno, line in enumerate(text[4:end].split("\n"), 2):
		for number in NUMBER_RE.findall(line):
			scope.number(rel, float(number) if "." in number else int(number), "static_value", lineno)


def codeLines(scope, rel, text, kind, inTests):
	"""Shell and TypeScript, line based (comment lines skipped): home paths, settings names, environment reads and sets,
	shell fallbacks and numbers."""
	comment = "#" if kind == "shell" else "//"
	for lineno, raw in enumerate(text.splitlines(), 1):
		line = raw.strip()
		if not line or line.startswith(comment) or (kind == "ts" and line.startswith(("*", "/*"))):
			continue
		codeLine(scope, rel, line, kind, inTests, lineno)


def codeLine(scope, rel, line, kind, inTests, lineno):
	for match in HOME_PATH_RE.findall(line):
		scope.add("home_path", rel, match.rstrip("/."))
	for name in jsonNames(line):
		jsonName(scope, rel, name)
	if kind == "shell":
		shellEnv(scope, rel, line, inTests)
	else:
		tsEnv(scope, rel, line, inTests)
	if not inTests:
		for number in NUMBER_RE.findall(line):
			scope.number(rel, float(number) if "." in number else int(number), "literal", lineno)


def shellEnv(scope, rel, line, inTests):
	for name in {a or b for a, b in SHELL_ENV_SET.findall(line)}:
		scope.env(rel, "env_set", name, inTests)
	for name in SHELL_ENV_READ.findall(line):
		scope.env(rel, "env_read", name, inTests)
	for name, value in SHELL_FALLBACK.findall(line):
		if name not in SHELL_BUILTINS and not inTests:
			scope.add("fallback", rel, f"${name} -> {value!r}")


def tsEnv(scope, rel, line, inTests):
	for a, b in TS_ENV.findall(line):
		scope.env(rel, "env_read", a or b, inTests)
	for verb, name in TS_ENGINE_ENV.findall(line):
		scope.env(rel, "env_read" if verb == "get" else "env_set", name, inTests)


def references(scope, rel, text, kind, homeLabel):
	"""Text forms (home paths everywhere, links and relative words in markdown) and, by language, the shell, TypeScript
	and mod JSON forms; Python's are in inventory_python (it needs the parsed tree). homeLabel(ref) spells a home
	reference for the findings (the CLI owns the spelling)."""
	posix = rel.as_posix()
	if rel in (SELF_TEST, SNAPSHOT) or scope.gitignored(posix):
		return
	history = any(fnmatch.fnmatchcase(posix, glob) for glob in scope.historyFiles)
	homePaths(scope, posix, enumerate(text.splitlines(), 1), history, homeLabel)
	if rel.suffix == ".md":
		markdown(scope, posix, text, history)
	elif kind == "shell":
		shellPaths(scope, posix, text)
	elif kind == "ts":
		tsImports(scope, posix, text)
	elif rel.suffix == ".json" and rel.parts[0] == "mods":
		modJson(scope, posix, text)


def homePaths(scope, rel, lines, history, homeLabel):
	for lineno, line in lines:
		for match in scope.homeRef.finditer(line):
			ref = homeRefOf(match, line)
			if not ref:
				continue
			if ref.startswith("hooks/"):
				scope.add("hook_ref", rel, ref)
			if history:
				scope.unchecked(rel, "history file")
				continue
			checkRef(scope, rel, lineno, [posixpath.normpath(ref)], homeLabel(ref), "home path")


def homeRefOf(match, line):
	"""The home-relative reference of one match; a placeholder after it cuts the path to the segments before it."""
	raw = match.group(1) or ""
	if match.end() < len(line) and line[match.end()] in PLACEHOLDER_CHARS:
		raw = raw[:raw.rfind("/")] if "/" in raw else ""
	return raw.rstrip("./")


def markdown(scope, rel, text, history):
	fileDir = posixpath.dirname(rel) or "."
	bases = markdownBases(rel, fileDir)
	fence = False
	for lineno, line in enumerate(text.splitlines(), 1):
		if line.lstrip().startswith(FENCE):
			fence = not fence
			continue
		if fence:
			continue
		for target in MD_LINK.findall(line):
			link(scope, rel, lineno, target, fileDir)
		for span in INLINE_CODE.findall(line):
			for word in span.split():
				wordCheck(scope, rel, lineno, word, bases, history)


def markdownBases(rel, fileDir):
	"""The directories a relative word is resolved against: the file's, its skill's root and the home root."""
	parts = rel.split("/")
	bases = [fileDir]
	if parts[0] == "skills" and len(parts) > 2:
		bases.append("/".join(parts[:2]))
	bases.append(".")
	return bases


def link(scope, rel, lineno, target, fileDir):
	path = re.split(r"[#?]", target, maxsplit=1)[0]
	if not path or "://" in target or target.startswith(("mailto:", "/", "~", "$")):
		return
	prefix = placeholderPrefix(path)
	if prefix is None:
		scope.unchecked(rel, "placeholder")
		return
	checkRef(scope, rel, lineno, [posixpath.normpath(posixpath.join(fileDir, prefix))], target, "md link")


def wordCheck(scope, rel, lineno, word, bases, history):
	word = LINE_SUFFIX.sub("", word.strip("\"'(),;"))
	if "/" not in word:
		if BARE_NAME.fullmatch(word):
			scope.unchecked(rel, "bare file name")
		return
	if word.startswith(("~", "$", "/")) or "://" in word or not PATH_WORD.fullmatch(word):
		return  # home paths are checked above; absolute and non-path words aren't home references
	if history:
		scope.unchecked(rel, "history file")
		return
	prefix = placeholderPrefix(word)
	if prefix is None:
		scope.unchecked(rel, "placeholder")
		return
	wordAnchored(scope, rel, lineno, word, prefix, bases)


def wordAnchored(scope, rel, lineno, word, prefix, bases):
	"""A relative word: checked in the bases where its first segment exists; not checked when none does."""
	dots = re.match(r"(?:\.\.?/)*", word).group(0)
	rest = word[len(dots):]
	first = dots + rest.split("/")[0] if "/" in rest else dots or "."
	anchored = [b for b in (bases[:1] if dots else bases) if scope.exists(f"{b}/{first}")]
	if not anchored:
		scope.unchecked(rel, "no home anchor")
		return
	checkRef(scope, rel, lineno, [posixpath.normpath(posixpath.join(b, prefix)) for b in anchored], word, "relative path")


def shellPaths(scope, rel, text):
	"""$var/... where var holds the script's own directory (or a path derived from it)."""
	where = {}
	fileDir = posixpath.dirname(rel) or "."
	for lineno, raw in enumerate(text.splitlines(), 1):
		line = raw.strip()
		if not line or line.startswith("#"):
			continue
		for rest in SH_SELF_PATH.findall(line):
			checkRef(scope, rel, lineno, [joinPath(fileDir, rest)], f"$(dirname $0){rest}", "shell path")
		for match in SH_VAR_PATH.finditer(line):
			shellVarPath(scope, rel, lineno, line, match, where)
		assign = SH_ASSIGN.match(line)
		if assign:
			name, value = assign.groups()
			where.pop(name, None)
			location = shellLocation(value, where, rel)
			if location is not None:
				where[name] = location


def shellVarPath(scope, rel, lineno, line, match, where):
	name = match.group(1) or match.group(2)
	base = where.get(name)
	if base is None:
		return
	end = match.end()
	if end < len(line) and line[end] in PLACEHOLDER_CHARS:
		scope.unchecked(rel, "dynamic shell path")
		return
	checkRef(scope, rel, lineno, [joinPath(base, match.group(3))], match.group(0), "shell path")


def joinPath(base, rest):
	return posixpath.normpath(posixpath.join(base, rest.lstrip("/") or "."))


def shellLocation(value, where, rel):
	"""A shell variable's value as a path relative to the root: the script's directory ($(dirname "$0"),
	readlink -f, BASH_SOURCE; nested dirname goes up), a dirname of a known variable, or one joined from it."""
	value = value.strip()
	if SH_SELF.search(value) and "dirname" in value:
		location = rel
		for _ in range(value.count("dirname")):
			location = posixpath.normpath(posixpath.join(location, ".."))
		suffix = re.search(r"\)\"?((?:/[\w.-]+)+)", value[value.rfind("dirname"):])
		return joinPath(location, suffix.group(1)) if suffix else location
	match = SH_DIRNAME_OF.match(value)
	if match and match.group(1) in where:
		return posixpath.normpath(posixpath.join(where[match.group(1)], ".."))
	match = SH_JOIN_OF.match(value)
	if match and match.group(1) in where:
		return joinPath(where[match.group(1)], match.group(2))
	return None


def tsImports(scope, rel, text):
	fileDir = posixpath.dirname(rel) or "."
	for lineno, raw in enumerate(text.splitlines(), 1):
		line = raw.strip()
		if line.startswith(("//", "*", "/*")):
			continue
		for spec in TS_IMPORT.findall(line):
			base = posixpath.normpath(posixpath.join(fileDir, spec))
			checkRef(scope, rel, lineno, [base + ext for ext in TS_EXTS], spec, "ts import")


def modJson(scope, rel, text):
	try:
		data = json.loads(text)
	except ValueError:
		return
	fileDir = posixpath.dirname(rel) or "."
	for _, value in jsonStrings(data):
		if value.startswith(("./", "../")):
			prefix = placeholderPrefix(value)
			if prefix is None:
				scope.unchecked(rel, "placeholder")
				continue
			checkRef(scope, rel, lineOf(text, value), [posixpath.normpath(posixpath.join(fileDir, prefix))], value,
				"mod json path")


def settingsValues(scope, name, text, data, homeLabel):
	"""Hook and helper commands in Claude Code's settings: only values of keys named "command" or ending in "Helper"
	are checked; a home path anywhere else is unchecked (the permission and sandbox lists name paths that may well not
	exist: a deny rule)."""
	for key, value in jsonStrings(data):
		if key == "command" or key.endswith("Helper"):
			homePaths(scope, name, [(lineOf(text, value), value)], False, homeLabel)
		elif scope.homeRef.search(value):
			scope.unchecked(name, "settings value outside a command")
