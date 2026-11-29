#!/usr/bin/env python3
"""Inventory of how ~/.claude reaches its settings.

Lists, per file, every place that names a settings file, a home path, an environment variable or a copy of a setting value:
- config_ref:   a code file names a settings file (home defaults in config/*.json, code data in hooks/<role>/*.json,
                mods/*/config.json, templates/*.json, or a repo file under .claude/)
- home_path:    a code file spells a path into ~/.claude itself (~/.claude, $HOME/.claude, Path.home())
- env_read / env_set: a code file reads or sets an environment variable (in Python also through a
                module-level string constant: DIR_ENV = "X"; os.environ.get(DIR_ENV); in a mod also
                through the engine API: $.env.get('X') / $.env.set('X', v))
- fallback:     code reads a settings key with its own default (`x.get("key", 0)`, shell `${VAR:-x}`; not the
                loader's own homeconfig.get(<section>, <key>), whose second argument is the key): a
                second default, and a missing key silently becomes that value (often 0 = feature off).
                Python only where the file can reach settings: it imports a home module (hooks/, config/)
                or names a settings file; a script that reads only other records (Claude Code's usage
                fields, say) has no settings to fall back from
- literal:      a number in code equal to a numeric value of a home settings file (a second copy); only
                numbers >= 100 or non-trivial floats, smaller ones match by coincidence. Not counted: a
                Python slice bound (`text[:300]`, a display width; a width that is a setting goes through
                the settings, as crap-gate's reason_max_chars does)
- static_value: the same in a markdown frontmatter block (agent and skill frontmatter Claude Code reads)
Neither counts a line of a mirror block (hooks/lib/mirrors.py: a mod's hand-kept copy of its settings file, which
a test (not included in the public version) keeps equal).
- missing_ref:  a path a home file names does not exist (every referenced path exists, so a rename
                or move can't leave a dangling reference). Token "line N: <reference> (<form>)". Forms:
  - home path: ~/.claude/<p>, $HOME/.claude/<p>, ${HOME}/.claude/<p> or the literal home directory, in any
    scanned file (comments and docs included) and in the hook and helper commands of settings.json
    (values of keys named "command" or ending in "Helper"). A top-level name that is neither in the tree
    nor a runtime name (config/registry/path-refs.json runtime_tops) is a finding too, so ~/.claude/hook/x fails.
  - md link: [text](target) in markdown outside code fences, relative to the file's directory.
  - relative path: a word with a "/" inside `inline code` in markdown, resolved against the file's
    directory, its skill's root (skills/<name>/) and the home root; checked when its first segment exists
    in one of them (./ and ../ words: the file's directory only, the first segment after the dots), else
    it is someone else's path (a repo's plans/, .claude/, ../worktrees/, a git ref) and only counted.
  - python join / python import: Python paths built from the file's own location (__file__, Path.home()
    / ".claude", "~/.claude/..." strings, names assigned those) with literal parts: os.path.join, `/`,
    joinpath, dirname, .parent, abspath/realpath/resolve. Imports of non-standard, non-third-party
    modules (path-refs third_party_modules) must resolve on the file's search path: its own directory plus
    the sys.path entries it adds (insert, append, slice assignment), plus hooks/lib/homepath.py's directories
    (read from the file's literal ROLE_DIRS, SHARED_DIR and CONFIG_DIR, never run: a scan doesn't execute what it
    scans; a file whose constants aren't literals is an error, exit 2) when the file imports homepath from one of them.
  - shell path: $var/... and ${var}/... where var is the script's own directory ($(dirname "$0"),
    readlink -f, BASH_SOURCE), a dirname of such a variable, or one joined from it.
  - ts import: a mod's relative import ('./x', '../types'), with the TypeScript extensions and index files;
    mod json path: a "./" or "../" string value in a mod's JSON (hooks.json "modules").
  A path listed in path-refs absent_paths (a file that must not exist) is an absence check: checked
  ("absent path") while it is absent, a missing_ref ("absent path present") once it exists.
  Placeholders (<x>, {x}, *, ?, $x) cut the path to the segments before them, which are still checked.
  Not checked, only counted in ref_unchecked (report only): runtime names, gitignored targets (and every
  reference inside a gitignored file), history files (path-refs history_files: their home paths and
  backticked paths; links still are), relative words without a home anchor, bare file names, paths
  outside the tree, joins and shell paths with a dynamic part, imports in a file whose sys.path gets a
  dynamic entry, relative imports, settings.json values outside a command. ref_skipped names a settings
  file that could not be read (a sandbox hides ~/.claude/settings.json): its commands were not checked,
  and the CLI says so; ref_checked counts what was checked, per form.
Report only (not in the snapshot): state_ref (literal names of runtime JSON files), hook_ref, ref_checked,
ref_unchecked, ref_skipped, test_env_set (a variable a test sets for itself or its subprocesses: not a setting,
so not env_set, but it is how a source "test" variable of the env registry stays in use; the registry's stale
check reads it for those variables only), env_lookup (a variable named in a homeconfig.env(...) call: it is how a
variable read only through the loader stays in use for that stale check).

Code is Python (parsed with ast, so comments and docstrings don't count), shell and TypeScript (line
based, comment lines skipped). Entries carry counts, not line numbers, so moving code doesn't churn
(missing_ref aside: it should be empty, and a finding has to say where it is).

The snapshot (hooks/tests/config-inventory.snapshot.json under --root, not included in the public version) holds the accepted entries: the test
fails on any entry the snapshot lacks and on any entry that is gone. --write-snapshot rewrites it, and
refuses to add entries unless --allow-new is given, so shrinking is one command and growing is explicit.

Usage: config-inventory.py [--root DIR] [--report] [--write-snapshot [--allow-new]]
"""
import argparse
import ast
import fnmatch
import json
import os
import posixpath
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402

SNAPSHOT = Path("hooks") / "tests" / "config-inventory.snapshot.json"
# The person's untracked overrides in config/ (homeconfig CONFIG_MODES): not home settings files.
PERSONAL_SETTINGS = ("local.json", "local.test.json")
SCAN_DIRS = ("hooks", "config", "skills", "agents", "mods", "templates", "scripts")
# Scanned for references only: prose, no code or settings in them.
REF_ONLY_FILES = ("README.md", "CLAUDE.md", "ARCHITECTURE.md")
# Claude Code's own settings at the home root: read for their commands only, and maybe hidden by a sandbox.
SETTINGS_FILES = ("settings.json",)
PATH_RULES = "path-refs"
SKIP_PARTS = {"__pycache__", ".trash", "node_modules", "types", ".git"}
IGNORE_FILE = "gitignore"  # an ignore file's name in a source tree; the home names it .gitignore
CODE_SUFFIXES = {".py": "python", ".sh": "shell", ".ts": "ts", ".tsx": "ts"}
ENFORCED = ("config_ref", "home_path", "env_read", "env_set", "fallback", "literal", "static_value", "missing_ref")
# Numbers too common to mean "a copy of a setting": small ints and unit conversions.
SMALL_INT = 100
UNIT_CONSTANTS = {60, 100, 1000, 1024, 3600, 86400}
SELF = Path("hooks") / "tools" / "config-inventory.py"
# Its test (not included in the public version) writes fake trees whose paths (~/.claude/hooks/gone.py, ...) are meant not to exist here.
SELF_TEST = Path("hooks") / "tests" / "test_config_inventory.py"
# A .get() fallback counts when the key has an underscore or the receiver is named like a settings object:
# short keys (kind, name, usd) are read from many other dicts.
CONFIG_RECEIVER = re.compile(r"conf|default|setting|spec|limit|sel|lang|template|schema|rule", re.I)
SHELL_BUILTINS = {"IFS", "PWD", "OLDPWD", "RANDOM", "LINENO"}
SHELL_FALLBACK = re.compile(r"\$\{([A-Z][A-Z0-9_]+):?-([^}]*)\}")
HOME_PATH_RE = re.compile(r"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/[\w./-]*)?")
SHELL_ENV_READ = re.compile(r"\$\{?([A-Z][A-Z0-9_]+)")
SHELL_ENV_SET = re.compile(r"(?:^|[\s;])(?:export\s+|unset\s+)?([A-Z][A-Z0-9_]+)=|(?:^|[\s;])unset\s+([A-Z][A-Z0-9_]+)")
TS_ENV = re.compile(r"process\.env(?:\.([A-Z][A-Z0-9_]+)|\[\s*['\"]([A-Z][A-Z0-9_]+)['\"]\s*\])")
# A mod's engine API: $.env.get('X') reads, $.env.set('X', ...) sets the Claude Code process's variable.
TS_ENGINE_ENV = re.compile(r"\$\.env\.(get|set)\(\s*['\"]([A-Z][A-Z0-9_]+)['\"]")
NUMBER_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])")
JSON_NAME_RE = re.compile(r"(?:^|[/\\])([\w.-]+\.json)$")

# -- references (missing_ref) ---------------------------------------------------------------------------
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
SH_JOIN_OF = re.compile(r"""^"?\$\{?(\w+)\}?((?:/[\w.-]*)+)"?$""")
SH_VAR_PATH = re.compile(r"\$(?:\{(\w+)\}|(\w+))((?:/[\w.-]*)+)")
SH_SELF_PATH = re.compile(r"""\$\(dirname\s+"?(?:\$\(readlink\s+-f\s+"?)?\$(?:0|\{0\}|\{BASH_SOURCE(?:\[0\])?\})"?\)?"?\)((?:/[\w.-]+)+)""")
PATH_PASS = {"os.path.abspath", "os.path.realpath", "os.path.normpath", "os.path.expanduser", "str", "os.fspath",
	"Path", "pathlib.Path", "PurePath", "pathlib.PurePath"}
PATH_CTORS = {"Path", "pathlib.Path", "PurePath", "pathlib.PurePath"}
LAYOUT_NAMES = ("ROLE_DIRS", "SHARED_DIR", "CONFIG_DIR")  # hooks/lib/homepath.py's module-level layout constants
DYNAMIC = ("dyn",)
HOME = ("home",)


def generatedLines(root):
	"""{file: 1-based line numbers} of the tree's mirror blocks (hooks/lib/mirrors.py mirroredLines)."""
	import mirrors  # hooks/lib, on the path through homepath

	return mirrors.mirroredLines(root)


class LayoutError(Exception):
	"""The scanned tree's hooks/lib/homepath.py can't be read as data; the message names the file."""


def parsedModule(path):
	try:
		return ast.parse(path.read_text(encoding="utf-8"))
	except (OSError, UnicodeDecodeError, SyntaxError, RecursionError, MemoryError, ValueError) as error:
		raise LayoutError(f"{path}: can't be read as python ({error!r})") from error


def literalOf(path, node):
	"""The literal value of the assignment node's right side; LayoutError when it is not one."""
	try:
		return ast.literal_eval(node.value)
	except (ValueError, TypeError, RecursionError, MemoryError) as error:
		raise LayoutError(f"{path}: {node.targets[0].id} is not a literal ({error!r})") from error


def layoutConstants(path):
	"""{name: value} of the module-level literal assignments of LAYOUT_NAMES in the python file at path; LayoutError
	for a file that can't be parsed, a name it doesn't assign or a value that isn't a literal."""
	found = {}
	for node in parsedModule(path).body:
		if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
				and node.targets[0].id in LAYOUT_NAMES:
			found[node.targets[0].id] = literalOf(path, node)
	missing = [name for name in LAYOUT_NAMES if name not in found]
	if missing:
		raise LayoutError(f"{path}: no module-level literal for {', '.join(missing)}")
	return found


def homepathSearch(root):
	"""The directories hooks/lib/homepath.py of the tree puts on sys.path (relative to root), [] without it. The
	file is read, never run (a scan must not execute what it scans): its three layout constants are literals, and
	the list is built with homepath.searchDirs's own formula, which a test checks for parity (not included in the public version)."""
	path = root / "hooks" / "lib" / "homepath.py"
	if not path.is_file():
		return []
	layout = layoutConstants(path)
	roles, shared, config = (layout[name] for name in LAYOUT_NAMES)
	if not (isinstance(roles, (tuple, list)) and all(isinstance(role, str) for role in roles)
			and isinstance(shared, str) and isinstance(config, str)):
		raise LayoutError(f"{path}: {', '.join(LAYOUT_NAMES)} are a tuple of names and two names")
	return [f"hooks/{role}" for role in roles] + [shared, config]


def scannedFiles(root):
	for top in SCAN_DIRS:
		base = root / top
		if not base.is_dir():
			continue
		for path in sorted(base.rglob("*")):
			rel = path.relative_to(root)
			if path.is_file() and not SKIP_PARTS.intersection(rel.parts) and rel not in (SNAPSHOT, SELF):
				yield rel


def settingsFiles(root):
	"""Home settings files: config/*.json (home.json; the person's untracked local.json and local.test.json aside,
	PERSONAL_SETTINGS), the registries in
	config/registry/*.json, the code data in hooks/*.json and hooks/<role>/*.json (tests/ aside), mods/*/config.json,
	templates/*.json."""
	found = [p for p in sorted((root / "config").glob("*.json")) if p.name not in PERSONAL_SETTINGS] \
		+ sorted((root / "config" / "registry").glob("*.json")) \
		+ [p for p in sorted((root / "hooks").glob("*.json")) + sorted((root / "hooks").glob("*/*.json"))
			if p.parent.name != "tests"] \
		+ sorted((root / "mods").glob("*/config.json"))
	return [p.relative_to(root) for p in found], sorted((root / "templates").glob("*.json"))


def numericDefaults(root, files):
	"""value -> sorted 'file:key.path' for every number in the home settings files."""
	values = {}

	def walk(node, where):
		if isinstance(node, bool):
			return
		if isinstance(node, (int, float)):
			values.setdefault(node, set()).add(where)
		elif isinstance(node, dict):
			for k, v in node.items():
				walk(v, f"{where}.{k}" if not where.endswith(":") else f"{where}{k}")
		elif isinstance(node, list):
			for i, v in enumerate(node):
				walk(v, f"{where}[{i}]")

	for rel in files:
		try:
			walk(json.loads((root / rel).read_text(encoding="utf-8")), f"{rel}:")
		except (OSError, ValueError):
			continue
	return {v: sorted(w) for v, w in values.items() if meaningful(v)}


def settingsKeys(root, files):
	"""Every key name in the home settings files and the repo templates ("_comment" aside)."""
	keys = set()

	def walk(node):
		if isinstance(node, dict):
			for k, v in node.items():
				keys.add(k)
				walk(v)
		elif isinstance(node, list):
			for v in node:
				walk(v)

	for path in files:
		try:
			walk(json.loads(Path(root, path).read_text(encoding="utf-8")))
		except (OSError, ValueError):
			continue
	return keys - {"_comment"}


def meaningful(value):
	if isinstance(value, float) and value.is_integer():
		value = int(value)
	if isinstance(value, int):
		return abs(value) >= SMALL_INT and value not in UNIT_CONSTANTS
	return value not in (0.0, 0.5, 1.0)


class Inventory:
	def __init__(self, root):
		self.root = Path(root).resolve()
		home, templates = settingsFiles(self.root)
		self.configNames = {p.name for p in home} | {p.name for p in templates}
		self.defaults = numericDefaults(self.root, home)
		self.keys = settingsKeys(self.root, home + [t.relative_to(self.root) for t in templates])
		self.generated = generatedLines(self.root)
		self.homeModules = {p.stem for pattern in ("hooks/*.py", "hooks/*/*.py", "config/*.py")
			for p in self.root.glob(pattern) if p.parent.name != "tests"}
		self.homeSearch = homepathSearch(self.root)
		rules = homeconfig.load(PATH_RULES)
		self.runtimeTops = set(rules["runtime_tops"])
		self.historyFiles = rules["history_files"]
		self.thirdParty = set(rules["third_party_modules"])
		self.absentPaths = set(rules["absent_paths"])
		self.forbidden = rules["forbidden_categories"]
		self.homeRef = homeRefPattern()
		self.ignoreRules = {}
		self.entries = {}

	def add(self, category, rel, token, n=1):
		bucket = self.entries.setdefault(category, {}).setdefault(str(rel), {})
		bucket[token] = bucket.get(token, 0) + n

	def run(self):
		for rel in scannedFiles(self.root):
			path = self.root / rel
			try:
				text = path.read_text(encoding="utf-8")
			except (OSError, UnicodeDecodeError):
				continue
			kind = CODE_SUFFIXES.get(rel.suffix)
			inTests = "tests" in rel.parts or rel.name.endswith((".test.ts", ".test.tsx"))
			if kind == "python":
				self.python(rel, text, inTests)
			elif kind:
				self.lines(rel, text, kind, inTests)
			elif rel.suffix == ".md":
				self.frontmatter(rel, text)
			self.references(rel, text, kind)
		for rel in refOnlyFiles(self.root):
			try:
				self.references(rel, (self.root / rel).read_text(encoding="utf-8"), None)
			except (OSError, UnicodeDecodeError):
				continue
		self.selfReferences()
		self.settingsReferences()
		return self

	# -- per language ---------------------------------------------------------------------------

	def python(self, rel, text, inTests):
		try:
			tree = ast.parse(text)
		except SyntaxError:
			self.add("parse_error", rel, "python")
			return
		docstrings, bounds = set(), sliceBounds(tree)
		self.names = moduleStrings(tree)
		self.readsSettings = bool(importedModules(tree) & self.homeModules) or any(
			name in self.configNames for node in ast.walk(tree)
			if isinstance(node, ast.Constant) and isinstance(node.value, str) for name in jsonNames(node.value))
		for node in ast.walk(tree):
			if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
				body = node.body
				if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
					docstrings.add(id(body[0].value))
		for node in ast.walk(tree):
			if isinstance(node, ast.Constant) and id(node) not in docstrings:
				if isinstance(node.value, str):
					self.string(rel, node.value)
				elif not inTests and isinstance(node.value, (int, float)) and not isinstance(node.value, bool) \
						and id(node) not in bounds:
					self.number(rel, node.value, "literal", node.lineno)
			elif isinstance(node, ast.Call):
				self.pythonCall(rel, node, inTests)
			elif isinstance(node, ast.Subscript) and isEnviron(node.value):
				key = self.envName(node.slice)
				if key:
					self.env(rel, "env_set" if isinstance(node.ctx, ast.Store) else "env_read", key, inTests)
			elif isinstance(node, ast.Compare) and any(isEnviron(c) for c in node.comparators):
				key = self.envName(node.left)
				if key:
					self.env(rel, "env_read", key, inTests)
			elif isinstance(node, ast.Dict) and any(k is None and isEnviron(v) for k, v in zip(node.keys, node.values)):
				for k in node.keys:
					key = constStr(k) if k is not None else None
					if key:
						self.env(rel, "env_set", key, inTests)
		if not self.gitignored(rel.as_posix()):
			self.pythonReferences(rel, tree)

	def envName(self, node):
		"""An environment variable's name: a string literal or a module-level string constant."""
		if isinstance(node, ast.Name):
			return self.names.get(node.id)
		return constStr(node)

	def env(self, rel, category, name, inTests):
		"""Environment variables; tests setting variables for their subprocesses aren't settings (report-only
		test_env_set)."""
		if name in SHELL_BUILTINS:
			return
		self.add("test_env_set" if inTests and category == "env_set" else category, rel, name)

	def pythonCall(self, rel, node, inTests):
		func = node.func
		name = dotted(func)
		if name in ("Path.home", "pathlib.Path.home"):
			self.add("home_path", rel, "Path.home()")
		if isinstance(func, ast.Attribute) and node.args:
			key = constStr(node.args[0])
			envKey = self.envName(node.args[0])
			if envKey and name == "homeconfig.env":
				self.add("env_lookup", rel, envKey)
			if envKey and (isEnviron(func.value) or name == "os.getenv" or func.attr in ("setenv", "delenv")):
				key = envKey
			if not key:
				return
			if func.attr in ("get", "setdefault", "pop") and isEnviron(func.value):
				self.env(rel, "env_set" if func.attr == "setdefault" else "env_read", key, inTests)
			elif name == "os.getenv":
				self.env(rel, "env_read", key, inTests)
			elif func.attr in ("setenv", "delenv"):
				self.env(rel, "env_set", key, inTests)
			elif func.attr == "get" and len(node.args) == 2 and key in self.keys and not inTests and self.readsSettings \
					and not (name or "").endswith("homeconfig.get") \
					and ("_" in key or CONFIG_RECEIVER.search(ast.unparse(func.value))):
				self.add("fallback", rel, f"{key} -> {ast.unparse(node.args[1])}")

	def lines(self, rel, text, kind, inTests):
		comment = "#" if kind == "shell" else "//"
		for lineno, raw in enumerate(text.splitlines(), 1):
			line = raw.strip()
			if not line or line.startswith(comment) or (kind == "ts" and line.startswith(("*", "/*"))):
				continue
			for match in HOME_PATH_RE.findall(line):
				self.add("home_path", rel, match.rstrip("/."))
			for name in jsonNames(line):
				self.jsonName(rel, name)
			if kind == "shell":
				sets = set()
				for a, b in SHELL_ENV_SET.findall(line):
					sets.add(a or b)
				for name in sets:
					self.env(rel, "env_set", name, inTests)
				for name in SHELL_ENV_READ.findall(line):
					self.env(rel, "env_read", name, inTests)
				for name, value in SHELL_FALLBACK.findall(line):
					if name not in SHELL_BUILTINS and not inTests:
						self.add("fallback", rel, f"${name} -> {value!r}")
			else:
				for a, b in TS_ENV.findall(line):
					self.env(rel, "env_read", a or b, inTests)
				for verb, name in TS_ENGINE_ENV.findall(line):
					self.env(rel, "env_read" if verb == "get" else "env_set", name, inTests)
			if not inTests:
				for number in NUMBER_RE.findall(line):
					self.number(rel, float(number) if "." in number else int(number), "literal", lineno)

	def frontmatter(self, rel, text):
		if not text.startswith("---\n"):
			return
		end = text.find("\n---", 4)
		if end < 0:
			return
		for lineno, line in enumerate(text[4:end].split("\n"), 2):
			for number in NUMBER_RE.findall(line):
				self.number(rel, float(number) if "." in number else int(number), "static_value", lineno)

	# -- shared -----------------------------------------------------------------------------------

	def string(self, rel, value):
		for match in HOME_PATH_RE.findall(value):
			self.add("home_path", rel, match.rstrip("/."))
		for name in jsonNames(value):
			self.jsonName(rel, name)

	def jsonName(self, rel, name):
		self.add("config_ref" if name in self.configNames else "state_ref", rel, name)

	def number(self, rel, value, category, lineno):
		keys = self.defaults.get(value)
		if keys and lineno not in self.generated.get(rel.as_posix(), ()):
			self.add(category, rel, f"{value} = {', '.join(keys)}")

	# -- references (missing_ref) -------------------------------------------------------------------

	def references(self, rel, text, kind):
		"""Text forms (home paths everywhere, links and relative words in markdown) and, by language, the
		shell, TypeScript and mod JSON forms; Python's are in pythonReferences (it needs the parsed tree)."""
		posix = rel.as_posix()
		if rel in (SELF_TEST, SNAPSHOT) or self.gitignored(posix):
			return
		history = any(fnmatch.fnmatchcase(posix, glob) for glob in self.historyFiles)
		self.homePaths(posix, enumerate(text.splitlines(), 1), history)
		if rel.suffix == ".md":
			self.markdown(posix, text, history)
		elif kind == "shell":
			self.shellPaths(posix, text)
		elif kind == "ts":
			self.tsImports(posix, text)
		elif rel.suffix == ".json" and rel.parts[0] == "mods":
			self.modJson(posix, text)

	def homePaths(self, rel, lines, history):
		for lineno, line in lines:
			for match in self.homeRef.finditer(line):
				raw = match.group(1) or ""
				if match.end() < len(line) and line[match.end()] in PLACEHOLDER_CHARS:
					raw = raw[:raw.rfind("/")] if "/" in raw else ""
				ref = raw.rstrip("./")
				if not ref:
					continue
				if ref.startswith("hooks/"):
					self.add("hook_ref", rel, ref)
				if history:
					self.unchecked(rel, "history file")
					continue
				self.check(rel, lineno, [posixpath.normpath(ref)], f"~/.claude/{ref}", "home path")

	def markdown(self, rel, text, history):
		fileDir = posixpath.dirname(rel) or "."
		parts = rel.split("/")
		bases = [fileDir]
		if parts[0] == "skills" and len(parts) > 2:
			bases.append("/".join(parts[:2]))
		bases.append(".")
		fence = False
		for lineno, line in enumerate(text.splitlines(), 1):
			if line.lstrip().startswith(FENCE):
				fence = not fence
				continue
			if fence:
				continue
			for target in MD_LINK.findall(line):
				self.link(rel, lineno, target, fileDir)
			for span in INLINE_CODE.findall(line):
				for word in span.split():
					self.word(rel, lineno, word, bases, history)

	def link(self, rel, lineno, target, fileDir):
		path = re.split(r"[#?]", target, maxsplit=1)[0]
		if not path or "://" in target or target.startswith(("mailto:", "/", "~", "$")):
			return
		prefix = placeholderPrefix(path)
		if prefix is None:
			self.unchecked(rel, "placeholder")
			return
		self.check(rel, lineno, [posixpath.normpath(posixpath.join(fileDir, prefix))], target, "md link")

	def word(self, rel, lineno, word, bases, history):
		word = LINE_SUFFIX.sub("", word.strip("\"'(),;"))
		if "/" not in word:
			if BARE_NAME.fullmatch(word):
				self.unchecked(rel, "bare file name")
			return
		if word.startswith(("~", "$", "/")) or "://" in word or not PATH_WORD.fullmatch(word):
			return  # home paths are checked above; absolute and non-path words aren't home references
		if history:
			self.unchecked(rel, "history file")
			return
		prefix = placeholderPrefix(word)
		if prefix is None:
			self.unchecked(rel, "placeholder")
			return
		dots = re.match(r"(?:\.\.?/)*", word).group(0)
		rest = word[len(dots):]
		first = dots + rest.split("/")[0] if "/" in rest else dots or "."
		anchored = [b for b in (bases[:1] if dots else bases) if (self.root / b / first).exists()]
		if not anchored:
			self.unchecked(rel, "no home anchor")
			return
		self.check(rel, lineno, [posixpath.normpath(posixpath.join(b, prefix)) for b in anchored], word,
			"relative path")

	def shellPaths(self, rel, text):
		"""$var/... where var holds the script's own directory (or a path derived from it)."""
		where = {}
		fileDir = posixpath.dirname(rel) or "."
		for lineno, raw in enumerate(text.splitlines(), 1):
			line = raw.strip()
			if not line or line.startswith("#"):
				continue
			for rest in SH_SELF_PATH.findall(line):
				self.check(rel, lineno, [joinPath(fileDir, rest)], f"$(dirname $0){rest}", "shell path")
			for match in SH_VAR_PATH.finditer(line):
				name = match.group(1) or match.group(2)
				base = where.get(name)
				if base is None:
					continue
				end = match.end()
				if end < len(line) and line[end] in PLACEHOLDER_CHARS:
					self.unchecked(rel, "dynamic shell path")
					continue
				self.check(rel, lineno, [joinPath(base, match.group(3))], match.group(0), "shell path")
			assign = SH_ASSIGN.match(line)
			if assign:
				name, value = assign.groups()
				where.pop(name, None)
				location = shellLocation(value, where, rel)
				if location is not None:
					where[name] = location

	def tsImports(self, rel, text):
		fileDir = posixpath.dirname(rel) or "."
		for lineno, raw in enumerate(text.splitlines(), 1):
			line = raw.strip()
			if line.startswith(("//", "*", "/*")):
				continue
			for spec in TS_IMPORT.findall(line):
				base = posixpath.normpath(posixpath.join(fileDir, spec))
				self.check(rel, lineno, [base + ext for ext in TS_EXTS], spec, "ts import")

	def modJson(self, rel, text):
		try:
			data = json.loads(text)
		except ValueError:
			return
		fileDir = posixpath.dirname(rel) or "."
		for _, value in jsonStrings(data):
			if value.startswith(("./", "../")):
				prefix = placeholderPrefix(value)
				if prefix is None:
					self.unchecked(rel, "placeholder")
					continue
				self.check(rel, lineOf(text, value), [posixpath.normpath(posixpath.join(fileDir, prefix))], value,
					"mod json path")

	def pythonReferences(self, rel, tree):
		"""Joins anchored at the file's own location or the home directory, and imports of home modules."""
		rel = rel.as_posix()
		paths = PythonPaths(rel, tree)
		for node in paths.outermostJoins():
			value = paths.value(node)
			if value == DYNAMIC:
				self.unchecked(rel, "dynamic join")
			elif value and value[0] == "loc":
				self.check(rel, node.lineno, [value[1]], ast.unparse(node), "python join")
		dirs, dynamic = paths.searchPath()
		if "homepath" in importedModules(tree) and any((self.root / d / "homepath.py").is_file() for d in dirs):
			dirs = list(dict.fromkeys(dirs + self.homeSearch))
		for node in ast.walk(tree):
			if isinstance(node, ast.ImportFrom) and node.level:
				self.unchecked(rel, "relative import")
				continue
			if isinstance(node, ast.Import):
				names = [alias.name.split(".")[0] for alias in node.names]
			elif isinstance(node, ast.ImportFrom) and node.module:
				names = [node.module.split(".")[0]]
			else:
				continue
			for name in names:
				if name in sys.stdlib_module_names or name in self.thirdParty or name == "__future__":
					continue
				if any((self.root / d / f"{name}.py").is_file() or (self.root / d / name).is_dir() for d in dirs):
					self.add("ref_checked", rel, "python import")
				elif dynamic:
					self.unchecked(rel, "import with dynamic sys.path")
				else:
					self.add("missing_ref", rel, f"line {node.lineno}: import {name} (not in {', '.join(dirs)})")

	def selfReferences(self):
		"""This file isn't scanned (its patterns and docstring are full of example paths), but its own joins
		and imports are real."""
		try:
			tree = ast.parse((self.root / SELF).read_text(encoding="utf-8"))
		except (OSError, SyntaxError):
			return
		self.pythonReferences(SELF, tree)

	def settingsReferences(self):
		"""Hook and helper commands in Claude Code's settings. A sandbox hides ~/.claude/settings.json, so an
		unreadable file is recorded in ref_skipped (and printed): never silently counted as checked. Only
		commands: the permission and sandbox lists name paths that may well not exist (a deny rule)."""
		for name in SETTINGS_FILES:
			try:
				text = (self.root / name).read_text(encoding="utf-8")
				data = json.loads(text)
			except OSError as error:
				self.add("ref_skipped", name, f"not readable here ({type(error).__name__}): its commands were not checked")
				continue
			except ValueError as error:
				self.add("ref_skipped", name, f"not valid JSON ({error}): its commands were not checked")
				continue
			for key, value in jsonStrings(data):
				if key == "command" or key.endswith("Helper"):
					self.homePaths(name, [(lineOf(text, value), value)], False)
				elif self.homeRef.search(value):
					self.unchecked(name, "settings value outside a command")

	def check(self, rel, lineno, candidates, shown, form):
		"""Recorded as checked when any candidate (paths relative to the root) exists; otherwise a finding,
		unless the first one is outside the tree, runtime, a hidden settings file or gitignored."""
		inside = [c for c in candidates if c != ".." and not c.startswith("../")]
		if not inside:
			self.unchecked(rel, "outside the tree")
			return
		if inside[0] in self.absentPaths:
			if (self.root / inside[0]).exists():
				self.add("missing_ref", rel, f"line {lineno}: {shown} ({form}; absent path present)")
			else:
				self.add("ref_checked", rel, "absent path")
			return
		if any((self.root / c).exists() for c in inside):
			self.add("ref_checked", rel, form)
			return
		target = inside[0]
		top = target.split("/")[0]
		if top in self.runtimeTops:
			self.unchecked(rel, "runtime path")
		elif top in SETTINGS_FILES:
			self.unchecked(rel, "settings file not visible here")
		elif self.gitignored(target):
			self.unchecked(rel, "gitignored")
		else:
			self.add("missing_ref", rel, f"line {lineno}: {shown} ({form})")

	def unchecked(self, rel, reason):
		self.add("ref_unchecked", rel, reason)

	def gitignored(self, rel):
		"""Whether git would ignore rel, from the .gitignore files inside the tree (a source tree's dot-less
		`gitignore` files read as them; no git call: a sandbox may hide
		.git). Git's rules for what the home's files use: each path level in turn, the .gitignore of every directory
		above it, a deeper file over a shallower one and the last matching line of a file winning; `!` re-includes;
		a trailing `/` matches directories only; a pattern with a `/` (leading or inside) is anchored to its
		file's directory, one without matches the name at any depth; `*` and `?` never match a `/`, `**` does. A
		directory that ends up
		ignored ignores everything under it (git doesn't look inside, so a `!` below can't re-include)."""
		parts = [p for p in rel.split("/") if p not in ("", ".")]
		for level in range(1, len(parts) + 1):
			isDir = level < len(parts) or (self.root / "/".join(parts)).is_dir()
			if self.ignoredAt(parts[:level], isDir):
				return True
		return False

	def ignoredAt(self, parts, isDir):
		"""The decision for one path (its parent directories not ignored): the last matching rule, deepest file last."""
		ignored = False
		for depth in range(len(parts)):
			sub = "/".join(parts[depth:])
			for negated, dirOnly, anchored, body in self.ignorePatterns("/".join(parts[:depth]) or "."):
				if dirOnly and not isDir:
					continue
				if globMatch(body, sub if anchored else parts[-1]):
					ignored = not negated
		return ignored

	def ignorePatterns(self, directory):
		"""(negated, directory only, anchored, glob) for each rule of directory's .gitignore, in file order. A source
		tree names its ignore files `gitignore` (no dot, so the repository holding it never reads them; the home
		tree names it .gitignore): that file, when present, is the directory's .gitignore."""
		if directory not in self.ignoreRules:
			folder = self.root / directory
			source = folder / IGNORE_FILE if (folder / IGNORE_FILE).is_file() else folder / ".gitignore"
			try:
				lines = source.read_text(encoding="utf-8").splitlines()
			except (OSError, UnicodeDecodeError):
				lines = []
			self.ignoreRules[directory] = [rule for rule in map(ignoreRule, lines) if rule]
		return self.ignoreRules[directory]


def moduleStrings(tree):
	"""Module-level NAME = "string" assignments (each name assigned once), for env names held in constants."""
	found, seen = {}, set()
	for stmt in tree.body:
		if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
			name = stmt.targets[0].id
			value = constStr(stmt.value)
			if name in seen:
				found.pop(name, None)
			elif value is not None:
				found[name] = value
			seen.add(name)
	return found


def importedModules(tree):
	"""Top-level names of every module the tree imports."""
	found = set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Import):
			found.update(alias.name.split(".")[0] for alias in node.names)
		elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
			found.add(node.module.split(".")[0])
	return found


def sliceBounds(tree):
	"""ids of the number constants that bound a slice (`s[:300]`, `s[-3:]`): lengths of what is shown."""
	found = set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Slice):
			for part in (node.lower, node.upper, node.step):
				if isinstance(part, ast.UnaryOp) and isinstance(part.op, ast.USub):
					part = part.operand
				if isinstance(part, ast.Constant):
					found.add(id(part))
	return found


def isEnviron(node):
	return dotted(node) in ("os.environ", "environ")


def dotted(node):
	parts = []
	while isinstance(node, ast.Attribute):
		parts.append(node.attr)
		node = node.value
	if isinstance(node, ast.Name):
		parts.append(node.id)
		return ".".join(reversed(parts))
	if isinstance(node, ast.Call):
		inner = dotted(node.func)
		return f"{inner}()" if inner else None
	return None


def constStr(node):
	return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def jsonNames(text):
	"""Settings-like JSON names in a string or line: whole literal names, not f-string fragments."""
	names = []
	for token in re.findall(r"[\w./\\-]+\.json\b", text):
		match = JSON_NAME_RE.search(token)
		if match and not match.group(1).startswith((".", "-")):
			names.append(match.group(1))
	return names


class PythonPaths:
	"""Static values of a Python file's path expressions: ("loc", path relative to the home root) for one
	built from the file's own location or the home directory with literal parts, DYNAMIC when such a base
	gets a part that isn't a literal, HOME for the home directory itself, None for anything else (a repo
	path, a function parameter: not a home reference)."""

	def __init__(self, rel, tree):
		self.rel = rel
		self.tree = tree
		self.assigned = singleAssignments(tree)
		self.busy = set()

	def value(self, node):
		if isinstance(node, ast.Name):
			return self.name(node.id)
		if isinstance(node, ast.Constant) and isinstance(node.value, str):
			return homeString(node.value)
		if isinstance(node, ast.Attribute) and node.attr == "parent":
			return parentOf(self.value(node.value))
		if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
			return self.join(self.value(node.left), [node.right])
		if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
			values = [self.value(v) for v in node.values]
			return next((v for v in values if v and v[0] == "loc"), next((v for v in values if v), None))
		if isinstance(node, ast.Call):
			return self.call(node)
		return None

	def name(self, name):
		if name == "__file__":
			return ("loc", self.rel)
		expr = self.assigned.get(name)
		if expr is None or name in self.busy:
			return None
		self.busy.add(name)
		try:
			return self.value(expr)
		finally:
			self.busy.discard(name)

	def call(self, node):
		name = dotted(node.func)
		if name in ("Path.home", "pathlib.Path.home"):
			return HOME
		if name in PATH_CTORS and len(node.args) > 1:
			return self.join(self.value(node.args[0]), node.args[1:])
		if name in PATH_PASS and len(node.args) == 1:
			return self.value(node.args[0])
		if name == "os.path.dirname" and len(node.args) == 1:
			return parentOf(self.value(node.args[0]))
		if name == "os.path.join" and node.args:
			return self.join(self.value(node.args[0]), node.args[1:])
		if isinstance(node.func, ast.Attribute):
			if node.func.attr in ("resolve", "absolute", "expanduser") and not node.args:
				return self.value(node.func.value)
			if node.func.attr == "joinpath":
				return self.join(self.value(node.func.value), node.args)
		return None

	def string(self, node):
		if isinstance(node, ast.Name) and node.id in self.assigned and node.id not in self.busy:
			return constStr(self.assigned[node.id])
		return constStr(node)

	def join(self, base, parts):
		if base is None or base == DYNAMIC:
			return base
		for part in parts:
			text = self.string(part)
			if text is None:
				return DYNAMIC
			if base == HOME:
				if text != ".claude" and not text.startswith(".claude/"):
					return None
				base, text = ("loc", "."), text[len(".claude"):].lstrip("/") or "."
			if text.startswith("/"):
				return None
			# A placeholder part (a glob "*.sh", a "{name}" template) ends the path: the segments before it are
			# still checked, the same cut the other forms make.
			prefix = placeholderPrefix(text)
			if prefix != text:
				return ("loc", posixpath.normpath(posixpath.join(base[1], prefix))) if prefix else base
			base = ("loc", posixpath.normpath(posixpath.join(base[1], text)))
		return base

	def isJoin(self, node):
		if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
			return True
		if not isinstance(node, ast.Call):
			return False
		name = dotted(node.func)
		return name == "os.path.join" or (name in PATH_CTORS and len(node.args) > 1) \
			or (isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath")

	def outermostJoins(self):
		joins = [n for n in ast.walk(self.tree) if self.isJoin(n)]
		inner = set()
		for node in joins:
			if isinstance(node, ast.BinOp):
				inner.add(id(node.left))
			elif dotted(node.func) == "os.path.join" or dotted(node.func) in PATH_CTORS:
				inner.add(id(node.args[0]))
			else:
				inner.add(id(node.func.value))
		return [n for n in joins if id(n) not in inner]

	def searchPath(self):
		"""(directories, dynamic): the file's own directory plus every sys.path entry it adds; dynamic when an
		entry isn't a home location (then an unresolved import isn't a finding)."""
		dirs, dynamic = [posixpath.dirname(self.rel) or "."], False
		for node in ast.walk(self.tree):
			if isinstance(node, ast.Call) and dotted(node.func) in ("sys.path.insert", "sys.path.append") and node.args:
				entries = node.args[-1:]
			elif isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)) and any(
					dotted(t.value if isinstance(t, ast.Subscript) else t) == "sys.path" for t in node.targets):
				entries = node.value.elts
			else:
				continue
			for entry in entries:
				value = self.value(entry)
				if value and value[0] == "loc":
					dirs.append(value[1])
				else:
					dynamic = True
		return list(dict.fromkeys(dirs)), dynamic


def singleAssignments(tree):
	"""name -> expression for names assigned exactly once in the file (any scope), so HERE = ... resolves."""
	found, seen = {}, set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
			name, value = node.targets[0].id, node.value
		elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
			name, value = node.target.id, node.value
		else:
			continue
		if name in seen:
			found.pop(name, None)
		else:
			found[name] = value
		seen.add(name)
	return found


def homeString(text):
	"""A string literal naming the home directory or a path under ~/.claude."""
	if text == "~":
		return HOME
	match = re.fullmatch(r"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/(.*))?", text)
	if not match:
		return None
	rest = match.group(1) or "."
	prefix = placeholderPrefix(rest)
	return ("loc", posixpath.normpath(prefix)) if prefix else None


def parentOf(value):
	if not value or value[0] != "loc":
		return None
	return ("loc", posixpath.normpath(posixpath.join(value[1], "..")))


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


def placeholderPrefix(path):
	"""The segments before the first one holding a placeholder (<x>, {x}, *, ?, $x); None when that is the
	first segment."""
	kept = []
	for segment in path.split("/"):
		if PLACEHOLDER_CHARS.intersection(segment):
			return "/".join(kept) or None
		kept.append(segment)
	return path


def globMatch(glob, path):
	"""Whether a .gitignore glob matches path: `*` and `?` stay within one segment, `**` crosses segments,
	[...] is a character class (fnmatch's `*` would match across `/`, so `/*` would ignore every nested path)."""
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


def ignoreRule(line):
	"""One .gitignore line as (negated, directory only, anchored, glob), None for a blank line or a comment."""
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


def homeRefPattern():
	"""~/.claude/<p>, $HOME/.claude/<p>, ${HOME}/.claude/<p> and the literal home directory's .claude/<p>."""
	prefixes = [r"~", r"\$HOME", r"\$\{HOME\}"]
	home = os.path.expanduser("~")
	if home not in ("", "/", "~"):
		prefixes.append(re.escape(home))
	return re.compile(r"(?<![\w$~])(?:" + "|".join(prefixes) + r")/\.claude(?:/([\w./-]*))?")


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


def refOnlyFiles(root):
	for name in REF_ONLY_FILES:
		if (root / name).is_file():
			yield Path(name)


# -- snapshot ---------------------------------------------------------------------------------------

def forbidden(entries, categories):
	"""The entries of the categories with no accepted debt (path-refs forbidden_categories)."""
	return {c: entries[c] for c in categories if entries.get(c)}


def enforced(entries):
	return {c: entries[c] for c in ENFORCED if entries.get(c)}


def flatten(entries):
	return {(c, f, t): n for c, files in entries.items() for f, tokens in files.items() for t, n in tokens.items()}


def compare(current, snapshot):
	"""(new, gone): entries above the snapshot's count, entries below it, as 'category file: token (+n)'."""
	cur, old = flatten(current), flatten(snapshot)
	new = [f"{c} {f}: {t} (+{n - old.get((c, f, t), 0)})" for (c, f, t), n in sorted(cur.items()) if n > old.get((c, f, t), 0)]
	gone = [f"{c} {f}: {t} (-{n - cur.get((c, f, t), 0)})" for (c, f, t), n in sorted(old.items()) if n > cur.get((c, f, t), 0)]
	return new, gone


def loadSnapshot(root):
	try:
		return json.loads((root / SNAPSHOT).read_text(encoding="utf-8")).get("entries", {})
	except (OSError, ValueError):
		return {}


def writeSnapshot(root, entries):
	data = {"_comment": "Accepted differences of the home config inventory, written by hooks/tools/config-inventory.py "
		"--write-snapshot; the test suite fails on any difference. Adding needs --allow-new and a "
		"reason in the commit.", "entries": entries}
	path = root / SNAPSHOT
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def scanOrExit(root):
	"""The Inventory run on root; exit 2 with the message for a scanned homepath that can't be read as data."""
	try:
		return Inventory(root).run()
	except LayoutError as error:
		print(f"config-inventory: {error}", file=sys.stderr)
		raise SystemExit(2) from error


def main(argv=None):
	parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	parser.add_argument("--root", default=str(homepath.HOME_ROOT), help="the ~/.claude tree to scan")
	parser.add_argument("--report", action="store_true", help="print every category as JSON, report-only ones too")
	parser.add_argument("--write-snapshot", action="store_true")
	parser.add_argument("--allow-new", action="store_true", help="let --write-snapshot add entries")
	args = parser.parse_args(argv)
	root = Path(args.root).resolve()
	inv = scanOrExit(root)
	if args.report:
		print(json.dumps(inv.entries, indent=1, sort_keys=True, ensure_ascii=False))
		return 0
	current = enforced(inv.entries)
	banned = forbidden(current, inv.forbidden)
	if banned:
		print(f"refused: categories with no accepted debt ({homeconfig.where(PATH_RULES)} forbidden_categories); "
			"fix them, --allow-new can't accept them:", *[r[:-5] for r in compare(banned, {})[0]], sep="\n  ")
		return 1
	new, gone = compare(current, loadSnapshot(root))
	if args.write_snapshot:
		if new and not args.allow_new:
			print("refused: entries the snapshot lacks (fix them, or pass --allow-new with a reason):", *new, sep="\n  ")
			return 1
		writeSnapshot(root, current)
		print(f"snapshot written: {len(flatten(current))} entries ({len(new)} added, {len(gone)} removed)")
		return 0
	for title, rows in (("new (not in the snapshot)", new), ("gone (rerun with --write-snapshot)", gone)):
		if rows:
			print(f"{title}:", *rows, sep="\n  ")
	totals = {c: sum(n for tokens in files.values() for n in tokens.values()) for c, files in current.items()}
	print("totals:", json.dumps(totals, sort_keys=True))
	print("references checked:", json.dumps(byToken(inv.entries.get("ref_checked", {})), sort_keys=True))
	print("references not checked (--report: ref_unchecked):",
		json.dumps(byToken(inv.entries.get("ref_unchecked", {})), sort_keys=True))
	for name, reasons in sorted(inv.entries.get("ref_skipped", {}).items()):
		for reason in reasons:
			print(f"skipped: {name} {reason}")
	return 1 if new or gone else 0


def byToken(files):
	"""token -> total count over files."""
	totals = {}
	for tokens in files.values():
		for token, n in tokens.items():
			totals[token] = totals.get(token, 0) + n
	return totals


if __name__ == "__main__":
	sys.exit(main())
