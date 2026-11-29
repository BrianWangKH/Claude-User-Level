#!/usr/bin/env python3
"""Conformance checker of the home conventions (hooks/RULES.md): the statically checkable rules, each
violation reported as `<rule> <file>:<line> <what>`.

Checked (rule ids of RULES.md; scope and vocabularies in config/registry/rules.json, homeconfig "rules"):
- S2  the state directory's name spelled outside its owner (hookonly.py): Python strings, shell lines
- S5  a dict literal written as JSON (json.dump, .write/.write_text of json.dumps) without a "schema" key
- S7  JSON written outside statefile.py (not atomic, no schema check)
- X1  a stored epoch (time.time() or a .timestamp() as a dict value), a timestamp format without %z, datetime.now() or
      utcnow() without an offset
- R2  a lower-case worker STATUS value or the verifier's pass/fail VERDICT in code or skill/agent text
- R4  a report header key matched with a regex or startswith outside the header parsers
- H2  a Python file indented with spaces (once per file, at its first space-indented block: indentation is
	  a property of the file); a function name that isn't
	  camelCase (once per function; pytest and ast names aside)
- H3  a hook entry point (hooks/<kebab-name>.py or hooks/<role>/<kebab-name>.py, tools aside) whose docstring has
      no `Fails: open|closed`
- SH2 a shell script without `set -euo pipefail`
- C1  a settings file (config/*.json, config/registry/*.json, hooks/<role>/*.json, templates/*.json) without a top-level
      _comment, or another "_" key than _comment / _note_<sibling>
- C3  a numeric settings value (config/*.json, config/registry/*.json) whose key has no unit suffix, nor a key
      above it (a value-as-key table: budget.fallback_minutes maps agent names to minutes)
- M2  a SKILL.md without name/description frontmatter or a `# ` title as its first body line
- M3  an agent without the required frontmatter fields
- T2  the test conftest doesn't set HOME for every test
- T3  a test naming the real home hooks directory (~/.claude/hooks) in code
- T4  a test module importing another test module
Tests are exempt from the code rules (S2, S5, S7, X1, R2, R4): they build legacy fixtures on purpose.

The snapshot (hooks/tests/conformance.snapshot.json under --root, not included in the public version) holds the accepted violations, counted per rule
and file (line numbers would churn): the test fails on any count above the snapshot (a new violation) and
on any count below it (shrink the snapshot with --write-snapshot, no flag needed). Growing it needs
--allow-new and a reason in the commit. A rule whose debt reached zero is listed in rules.json
forbidden_rules: a violation of it fails every run, --write-snapshot --allow-new included.

Usage: conformance.py [--root DIR] [--report] [--write-snapshot [--allow-new]]
  exit 0: matches the snapshot (or written); 1: differs, or --write-snapshot would add without --allow-new
"""

import argparse
import ast
import io
import json
import os
import re
import sys
import tokenize
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
# The person's untracked overrides in config/ (homeconfig CONFIG_MODES): not home settings files.
PERSONAL_SETTINGS = ("local.json", "local.test.json")
import homeconfig  # noqa: E402
import hookonly  # noqa: E402

SETTINGS = "rules"
SNAPSHOT = Path("hooks") / "tests" / "conformance.snapshot.json"
LOWER_HEADER = re.compile(r"\b(?:STATUS: (?:done|needs-decision|blocked)|VERDICT: (?:pass|fail))\b")
CAMEL = re.compile(r"^_{0,2}[a-z][a-zA-Z0-9]*$")
DUNDER = re.compile(r"^__\w+__$")
STRICT_SHELL = re.compile(r"^set\s+-([a-zA-Z]*)o\s+pipefail\b")
FAILS_LINE = re.compile(r"^Fails: (?:open|closed)\b", re.M)
FRONT_KEY = re.compile(r"^([A-Za-z][\w-]*):")
RE_FUNCS = {"re.compile", "re.match", "re.search", "re.fullmatch", "re.findall", "re.finditer", "re.sub", "re.split"}
TEXT_MATCHERS = {"startswith", "endswith"}
SETTINGS_TOPS = ("config", "hooks", "templates")
# Settings files one level down: the registries, and the code data next to the hooks of each role directory.
SETTINGS_SUBDIRS = {"config": ("registry",), "hooks": tuple(homepath.ROLE_DIRS)}


def dotted(node):
	if isinstance(node, ast.Name):
		return node.id
	if isinstance(node, ast.Attribute):
		base = dotted(node.value)
		return f"{base}.{node.attr}" if base else None
	return None


def isEpoch(node):
	"""time.time() or a datetime's .timestamp() (clock.now().timestamp()), also wrapped (int(time.time()),
	round(time.time(), 1))."""
	if not isinstance(node, ast.Call):
		return False
	if dotted(node.func) == "time.time" or (isinstance(node.func, ast.Attribute) and node.func.attr == "timestamp"):
		return True
	return any(isEpoch(a) for a in node.args)


def jsonDumpsIn(node):
	"""The json.dumps call a written expression is made of (json.dumps(x), json.dumps(x) + "\\n"), or None."""
	if isinstance(node, ast.Call) and dotted(node.func) == "json.dumps":
		return node
	if isinstance(node, ast.BinOp):
		return jsonDumpsIn(node.left) or jsonDumpsIn(node.right)
	return None


def strings(node):
	return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def frontmatter(text):
	"""(keys, line after the closing ---) of a markdown file's frontmatter, or (None, 0) without one."""
	lines = text.split("\n")
	if not lines or lines[0] != "---":
		return None, 0
	for index in range(1, len(lines)):
		if lines[index] == "---":
			keys = {m.group(1) for m in (FRONT_KEY.match(l) for l in lines[1:index]) if m}
			return keys, index + 1
	return None, 0


class Checker:
	def __init__(self, root):
		self.root = Path(root).resolve()
		self.rules = homeconfig.load(SETTINGS)
		self.headerKey = re.compile(r"\b(?:" + "|".join(map(re.escape, self.rules["header_keys"])) + r")\b")
		self.found = []

	def add(self, rule, rel, line, what):
		self.found.append((rule, rel, line, what))

	def files(self):
		skip = set(self.rules["skip_parts"])
		for top in self.rules["scan_dirs"]:
			base = self.root / top
			if not base.is_dir():
				continue
			for path in sorted(base.rglob("*")):
				rel = path.relative_to(self.root)
				if path.is_file() and not skip.intersection(rel.parts) and rel != SNAPSHOT:
					yield rel

	def run(self):
		for rel in self.files():
			try:
				text = (self.root / rel).read_text(encoding="utf-8")
			except (OSError, UnicodeDecodeError):
				continue
			posix = rel.as_posix()
			if rel.suffix == ".py":
				self.python(posix, text, "tests" in rel.parts)
			elif rel.suffix == ".sh":
				self.shell(posix, text)
			elif rel.suffix == ".md":
				self.markdown(posix, text)
			elif (
				rel.suffix == ".json"
				and rel.parts[0] in SETTINGS_TOPS
				and (len(rel.parts) == 2 or (len(rel.parts) == 3 and rel.parts[1] in SETTINGS_SUBDIRS.get(rel.parts[0], ())))
				and rel.name not in PERSONAL_SETTINGS
			):
				self.settingsFile(posix, text, rel.parts[0] == "config")
		self.conftest()
		return self

	def entries(self):
		out = {}
		for rule, rel, _line, _what in self.found:
			bucket = out.setdefault(rule, {})
			bucket[rel] = bucket.get(rel, 0) + 1
		return out

	# -- Python ----------------------------------------------------------------------------------

	def python(self, rel, text, inTests):
		try:
			tree = ast.parse(text)
		except SyntaxError as error:
			self.add("H2", rel, error.lineno or 0, "does not parse")
			return
		self.indentation(rel, text)
		docstrings = set()
		parents = {}
		for node in ast.walk(tree):
			for child in ast.iter_child_nodes(node):
				parents[id(child)] = node
			if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
				body = node.body
				if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
					docstrings.add(id(body[0].value))
		self.hookDocstring(rel, tree)
		codeRules = not inTests
		for node in ast.walk(tree):
			if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
				self.naming(rel, node)
			elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
				self.text(rel, node, inTests)
			elif isinstance(node, ast.Call) and codeRules:
				self.call(rel, node, parents)
			elif isinstance(node, ast.Dict) and codeRules and rel not in self.rules["time_source"]:
				if any(v is not None and isEpoch(v) for v in node.values):
					self.add("X1", rel, node.lineno, "epoch seconds (time.time(), .timestamp()) stored in an object; use clock.isoNow()")
			elif isinstance(node, (ast.Import, ast.ImportFrom)) and inTests:
				names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
				if any(n.startswith("test_") for n in names):
					self.add("T4", rel, node.lineno, "imports another test module; share helpers through conftest")

	def indentation(self, rel, text):
		"""H2 once per file: the first block indented with spaces stands for the file."""
		try:
			for token in tokenize.generate_tokens(io.StringIO(text).readline):
				if token.type == tokenize.INDENT and " " in token.string:
					self.add("H2", rel, token.start[0], "file indented with spaces (tabs: hooks/ruff.toml)")
					return
		except (tokenize.TokenError, SyntaxError):
			return

	def naming(self, rel, node):
		name = node.name
		if DUNDER.match(name) or name.startswith(tuple(self.rules["naming_exempt_prefixes"])):
			return
		if not CAMEL.match(name):
			self.add("H2", rel, node.lineno, f"function {name} is not camelCase")

	def hookDocstring(self, rel, tree):
		parts = rel.split("/")
		inHooks = parts[0] == "hooks" and (len(parts) == 2 or (len(parts) == 3 and parts[1] in homepath.ROLE_DIRS))
		if not inHooks or "-" not in parts[-1] or rel in self.rules["tools"]:
			return
		if not FAILS_LINE.search(ast.get_docstring(tree) or ""):
			self.add("H3", rel, 1, "the docstring has no `Fails: open|closed — <why>` line")

	def text(self, rel, node, inTests):
		value = node.value
		if inTests:
			if any(p in value for p in self.rules["test_forbidden_paths"]):
				self.add("T3", rel, node.lineno, "names the real home tree; load the tree under test")
			return
		if hookonly.NAME in value and rel not in self.rules["state_path_owner"]:
			self.add("S2", rel, node.lineno, "spells the state directory; use hookonly.stateDir / statefile")
		if LOWER_HEADER.search(value):
			self.add("R2", rel, node.lineno, "lower-case STATUS value or pass/fail VERDICT; use the upper-case enum")

	def call(self, rel, node, parents):
		name = dotted(node.func)
		attr = node.func.attr if isinstance(node.func, ast.Attribute) else None
		if (
			(name in RE_FUNCS or attr in TEXT_MATCHERS)
			and rel not in self.rules["header_parsers"]
			and any(self.headerKey.search(s) for a in node.args for s in strings(a))
		):
			self.add("R4", rel, node.lineno, "parses a report header field itself; use report_header.value")
		payload = None
		if name == "json.dump" and node.args:
			payload = node.args[0]
		elif attr in ("write", "write_text") and node.args and jsonDumpsIn(node.args[0]) is not None:
			dumps = jsonDumpsIn(node.args[0])
			payload = dumps.args[0] if dumps.args else None
			payload = payload if payload is not None else dumps
		if payload is not None and rel not in self.rules["tools"] and rel not in self.rules["state_writers"]:
			self.add("S7", rel, node.lineno, "writes JSON directly; use statefile.write / writeJson / appendJsonl")
			if (
				isinstance(payload, ast.Dict)
				and None not in payload.keys
				and "schema" not in [k.value for k in payload.keys if isinstance(k, ast.Constant)]
			):
				self.add("S5", rel, node.lineno, 'writes an object without a "schema" field')
		if rel in self.rules["time_source"]:
			return
		if attr == "strftime" and any("%H" in s and "%z" not in s for a in node.args for s in strings(a)):
			self.add("X1", rel, node.lineno, "timestamp format without %z; use clock.isoNow()")
		if name in ("datetime.utcnow", "datetime.datetime.utcnow") or (
			name in ("datetime.now", "datetime.datetime.now")
			and not node.args
			and not node.keywords
			and not isinstance(parents.get(id(node)), ast.Attribute)
		):
			self.add("X1", rel, node.lineno, "datetime without an offset; use clock.now()")

	# -- shell, markdown, settings, tests ----------------------------------------------------------

	def shell(self, rel, text):
		lines = text.splitlines()
		strict = [m.group(1) for m in (STRICT_SHELL.match(l.strip()) for l in lines) if m]
		if not any("e" in flags and "u" in flags for flags in strict):
			self.add("SH2", rel, 1, "no `set -euo pipefail`")
		for lineno, line in enumerate(lines, 1):
			if hookonly.NAME in line and not line.lstrip().startswith("#"):
				self.add("S2", rel, lineno, "spells the state directory; let a Python helper own the path")
			if LOWER_HEADER.search(line):
				self.add("R2", rel, lineno, "lower-case STATUS value or pass/fail VERDICT")

	def markdown(self, rel, text):
		parts = rel.split("/")
		if parts[0] in ("skills", "agents", "hooks"):
			for lineno, line in enumerate(text.splitlines(), 1):
				if LOWER_HEADER.search(line):
					self.add("R2", rel, lineno, "lower-case STATUS value or pass/fail VERDICT")
		if parts[0] == "skills" and parts[-1] == "SKILL.md":
			keys, body = frontmatter(text)
			missing = sorted(set(self.rules["skill_frontmatter"]) - (keys or set()))
			if missing:
				self.add("M2", rel, 1, f"frontmatter lacks {', '.join(missing)}")
			rest = [l for l in text.split("\n")[body:] if l.strip()]
			if not rest or not rest[0].startswith("# "):
				self.add("M2", rel, body + 1, "the body doesn't start with a `# <Title>` line")
		elif parts[0] == "agents" and len(parts) == 2:
			keys, _body = frontmatter(text)
			missing = [k for k in self.rules["agent_frontmatter"] if k not in (keys or set())]
			if missing:
				self.add("M3", rel, 1, f"frontmatter lacks {', '.join(missing)}")

	def settingsFile(self, rel, text, units):
		try:
			data = json.loads(text)
		except ValueError:
			self.add("C1", rel, 1, "not valid JSON")
			return
		lines = text.splitlines()

		def lineOf(key):
			needle = json.dumps(key) + ":"
			return next((i for i, l in enumerate(lines, 1) if needle in l.replace('": ', '":')), 1)

		if not isinstance(data, dict) or "_comment" not in data:
			self.add("C1", rel, 1, "no top-level _comment")
		if isinstance(data, dict):
			self.settingsKeys(rel, data, True, units, lineOf)

	def settingsKeys(self, rel, node, top, units, lineOf, unit=False):
		"""unit: a key above this node ends in a unit (a value-as-key table such as budget.fallback_minutes)."""
		if isinstance(node, list):
			for item in node:
				self.settingsKeys(rel, item, False, units, lineOf, unit)
			return
		if not isinstance(node, dict):
			return
		for key, value in node.items():
			if key.startswith("_"):
				ok = (key == "_comment" and top) or (key.startswith("_note_") and key[len("_note_") :] in node)
				if not ok:
					self.add("C1", rel, lineOf(key), f"comment key {key}: only a top-level _comment and _note_<key>")
				continue
			hasUnit = unit or key.endswith(tuple(self.rules["unit_suffixes"]))
			if (
				units
				and isinstance(value, (int, float))
				and not isinstance(value, bool)
				and key not in self.rules["unitless_keys"]
				and not hasUnit
			):
				self.add("C3", rel, lineOf(key), f"numeric key {key} has no unit suffix")
			self.settingsKeys(rel, value, False, units, lineOf, hasUnit)

	def conftest(self):
		rel = "hooks/tests/conftest.py"
		try:
			tree = ast.parse((self.root / rel).read_text(encoding="utf-8"))
		except (OSError, SyntaxError):
			return
		for node in ast.walk(tree):
			if (
				isinstance(node, ast.Call)
				and isinstance(node.func, ast.Attribute)
				and node.func.attr == "setenv"
				and node.args
				and isinstance(node.args[0], ast.Constant)
				and node.args[0].value == "HOME"
			):
				return
		self.add("T2", rel, 1, "no autouse fixture sets HOME (and the other registered variables) per test")


# -- snapshot ------------------------------------------------------------------------------------------


def compare(current, accepted):
	"""(new, gone): {rule: {file: n}} above and below the snapshot."""
	new, gone = {}, {}
	for rule in set(current) | set(accepted):
		mine, theirs = current.get(rule, {}), accepted.get(rule, {})
		for rel in set(mine) | set(theirs):
			delta = mine.get(rel, 0) - theirs.get(rel, 0)
			if delta > 0:
				new.setdefault(rule, {})[rel] = delta
			elif delta < 0:
				gone.setdefault(rule, {})[rel] = -delta
	return new, gone


def loadSnapshot(root):
	try:
		with open(root / SNAPSHOT, encoding="utf-8") as f:
			return json.load(f)["entries"]
	except (OSError, ValueError, KeyError):
		return {}


def writeSnapshot(root, entries):
	body = {
		"_comment": "Accepted debt of the home conventions (hooks/RULES.md), per rule and file, written by "
		"hooks/tools/conformance.py --write-snapshot; the conformance test (not included in the public version) fails on any difference. It may only "
		"shrink: adding needs --allow-new and a reason in the commit.",
		"entries": {rule: dict(sorted(files.items())) for rule, files in sorted(entries.items())},
	}
	(root / SNAPSHOT).parent.mkdir(parents=True, exist_ok=True)
	(root / SNAPSHOT).write_text(json.dumps(body, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def forbidden(entries, rules):
	"""{rule: {file: n}} of entries under a rule with no accepted debt (rules.json forbidden_rules)."""
	return {rule: files for rule, files in entries.items() if rule in rules["forbidden_rules"] and files}


def describe(found, new):
	lines = []
	for rule, rel, line, what in sorted(found, key=lambda f: (f[0], f[1], f[2])):
		if rel in new.get(rule, {}):
			lines.append(f"{rule} {rel}:{line} {what}")
	return lines


def main(argv=None):
	parser = argparse.ArgumentParser(description="Check the home conventions (hooks/RULES.md).")
	parser.add_argument("--root", default=str(homepath.HOME_ROOT))
	parser.add_argument("--report", action="store_true", help="print every violation as JSON")
	parser.add_argument("--write-snapshot", action="store_true")
	parser.add_argument("--allow-new", action="store_true")
	args = parser.parse_args(argv)
	root = Path(args.root).resolve()
	checker = Checker(root).run()
	current = checker.entries()
	if args.report:
		print(
			json.dumps(
				{"entries": current, "violations": [f"{r} {f}:{l} {w}" for r, f, l, w in checker.found]}, indent=1
			)
		)
		return 0
	banned = forbidden(current, checker.rules)
	if banned:
		print(f"conformance: these rules have no accepted debt ({homeconfig.where(SETTINGS)} forbidden_rules); fix "
			"the violation, --allow-new can't accept it:")
		print("\n".join(describe(checker.found, banned)))
		return 1
	new, gone = compare(current, loadSnapshot(root))
	if args.write_snapshot:
		if new and not args.allow_new:
			print("conformance: new violations; fix them, or accept with --allow-new and say why in the commit:")
			print("\n".join(describe(checker.found, new)))
			return 1
		writeSnapshot(root, current)
		print(f"conformance: wrote {SNAPSHOT}")
		return 0
	if not new and not gone:
		return 0
	if new:
		print("conformance: new violations (hooks/RULES.md names the rule and the helper to use):")
		print("\n".join(describe(checker.found, new)))
	if gone:
		print("conformance: fewer violations than the snapshot; lock the gain in with --write-snapshot:")
		for rule, files in sorted(gone.items()):
			for rel, n in sorted(files.items()):
				print(f"{rule} {rel}: {n} fewer")
	return 1


if __name__ == "__main__":
	sys.exit(main())
