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
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
from inventory_entries import (ENFORCED, SELF, SNAPSHOT, Scope, byToken, compare, countsByCategory,  # noqa: E402,F401
	enforced, flatten, forbidden, snapshotText)  # ENFORCED: the tests read it from this module
from inventory_ignore import ignoredPath, ignoreRulesOf  # noqa: E402
from inventory_layout import LayoutError, homepathDirs  # noqa: E402
from inventory_python import pythonReferences  # noqa: E402
from inventory_refs import SETTINGS_FILES  # noqa: E402
from inventory_scan import scanFile  # noqa: E402
from inventory_text import homeRefPattern, keyNames, numberDefaults, references, settingsValues  # noqa: E402

SCAN_DIRS = ("hooks", "config", "skills", "agents", "mods", "templates", "scripts")
# Scanned for references only: prose, no code or settings in them.
REF_ONLY_FILES = ("README.md", "CLAUDE.md", "ARCHITECTURE.md")
# The person's untracked overrides in config/: not home settings files.
PERSONAL_SETTINGS = ("local.json", "local.test.json")
SKIP_PARTS = {"__pycache__", ".trash", "node_modules", "types", ".git"}
IGNORE_FILE = "gitignore"  # an ignore file's name in a source tree; the home names it .gitignore
PATH_RULES = "path-refs"


def homeLabel(ref):
	"""The spelling of a home reference in the findings: the path as the person writes it."""
	return f"~/.claude/{ref}"


class Inventory:
	def __init__(self, root):
		self.root = Path(root).resolve()
		self.ignoreRules = {}
		home, templates = settingsFiles(self.root)
		self.scope = Scope()
		self.scope.configNames = {p.name for p in home} | {p.name for p in templates}
		self.scope.defaults = numericDefaults(self.root, home)
		self.scope.keys = settingsKeys(self.root, home + [t.relative_to(self.root) for t in templates])
		self.scope.generated = generatedLines(self.root)
		self.scope.homeModules = {p.stem for pattern in ("hooks/*.py", "hooks/*/*.py", "config/*.py")
			for p in self.root.glob(pattern) if p.parent.name != "tests"}
		self.scope.homeSearch = homepathSearch(self.root)
		rules = homeconfig.load(PATH_RULES)
		self.scope.runtimeTops = set(rules["runtime_tops"])
		self.scope.historyFiles = rules["history_files"]
		self.scope.thirdParty = set(rules["third_party_modules"])
		self.scope.absentPaths = set(rules["absent_paths"])
		self.scope.forbidden = rules["forbidden_categories"]
		self.scope.homeRef = homeRefPattern(os.path.expanduser("~"))
		self.scope.exists, self.scope.isFile, self.scope.isDir = self.existsAt, self.isFileAt, self.isDirAt
		self.scope.gitignored = self.gitignored

	def existsAt(self, rel):
		return (self.root / rel).exists()

	def isFileAt(self, rel):
		return (self.root / rel).is_file()

	def isDirAt(self, rel):
		return (self.root / rel).is_dir()

	def run(self):
		for rel in scannedFiles(self.root):
			try:
				text = (self.root / rel).read_text(encoding="utf-8")
			except (OSError, UnicodeDecodeError):
				continue
			scanFile(self.scope, rel, text, homeLabel)
		for rel in refOnlyFiles(self.root):
			try:
				references(self.scope, rel, (self.root / rel).read_text(encoding="utf-8"), None, homeLabel)
			except (OSError, UnicodeDecodeError):
				continue
		self.selfReferences()
		self.settingsReferences()
		return self

	def selfReferences(self):
		"""This file's own joins and imports are real (its patterns and docstring are full of example paths: not scanned)."""
		try:
			tree = ast.parse((self.root / SELF).read_text(encoding="utf-8"))
		except (OSError, SyntaxError):
			return
		pythonReferences(self.scope, SELF, tree)

	def settingsReferences(self):
		"""An unreadable settings file is recorded in ref_skipped (and printed): never silently counted as checked."""
		for name in SETTINGS_FILES:
			try:
				text = (self.root / name).read_text(encoding="utf-8")
				data = json.loads(text)
			except OSError as error:
				self.scope.add("ref_skipped", name, f"not readable here ({type(error).__name__}): its commands were not checked")
				continue
			except ValueError as error:
				self.scope.add("ref_skipped", name, f"not valid JSON ({error}): its commands were not checked")
				continue
			settingsValues(self.scope, name, text, data, homeLabel)

	def gitignored(self, rel):
		return ignoredPath(self.ignorePatterns, rel, self.isDirAt)

	def ignorePatterns(self, directory):
		"""(negated, directory only, anchored, glob) for each rule of directory's ignore file, in file order. A source
		tree names its ignore files `gitignore` (no dot, so the repository holding it never reads them; the home
		tree names it .gitignore): that file, when present, is the directory's .gitignore."""
		if directory not in self.ignoreRules:
			folder = self.root / directory
			source = folder / IGNORE_FILE if (folder / IGNORE_FILE).is_file() else folder / ".gitignore"
			try:
				lines = source.read_text(encoding="utf-8").splitlines()
			except (OSError, UnicodeDecodeError):
				lines = []
			self.ignoreRules[directory] = ignoreRulesOf(lines)
		return self.ignoreRules[directory]


def generatedLines(root):
	"""{file: 1-based line numbers} of the tree's mirror blocks (hooks/lib/mirrors.py mirroredLines)."""
	import mirrors  # hooks/lib, on the path through homepath

	return mirrors.mirroredLines(root)


def homepathSearch(root):
	"""The directories hooks/lib/homepath.py of the tree puts on sys.path (relative to root), [] without it. The
	file is read, never run (a scan must not execute what it scans)."""
	path = root / "hooks" / "lib" / "homepath.py"
	if not path.is_file():
		return []
	try:
		text = path.read_text(encoding="utf-8")
	except (OSError, ValueError) as error:
		raise LayoutError(f"{path}: can't be read as python ({error!r})") from error
	return homepathDirs(str(path), text)


def settingsFiles(root):
	"""Home settings files: config/*.json (home.json; the person's untracked local settings aside,
	PERSONAL_SETTINGS), the registries in config/registry/*.json, the code data in hooks/*.json and hooks/<role>/*.json
	(tests/ aside), mods/*/config.json, and templates/*.json (repo templates, returned apart)."""
	found = [p for p in sorted((root / "config").glob("*.json")) if p.name not in PERSONAL_SETTINGS] \
		+ sorted((root / "config" / "registry").glob("*.json")) \
		+ [p for p in sorted((root / "hooks").glob("*.json")) + sorted((root / "hooks").glob("*/*.json"))
			if p.parent.name != "tests"] \
		+ sorted((root / "mods").glob("*/config.json"))
	return [p.relative_to(root) for p in found], sorted((root / "templates").glob("*.json"))


def numericDefaults(root, files):
	"""value -> sorted 'file:key.path' for every number in the home settings files."""
	documents = []
	for rel in files:
		try:
			documents.append((f"{rel}:", json.loads((root / rel).read_text(encoding="utf-8"))))
		except (OSError, ValueError):
			continue
	return numberDefaults(documents)


def settingsKeys(root, files):
	"""Every key name in the home settings files and the repo templates ("_comment" aside)."""
	documents = []
	for path in files:
		try:
			documents.append(json.loads(Path(root, path).read_text(encoding="utf-8")))
		except (OSError, ValueError):
			continue
	return keyNames(documents)


def scannedFiles(root):
	for top in SCAN_DIRS:
		base = root / top
		if not base.is_dir():
			continue
		for path in sorted(base.rglob("*")):
			rel = path.relative_to(root)
			if path.is_file() and not SKIP_PARTS.intersection(rel.parts) and rel not in (SNAPSHOT, SELF):
				yield rel


def refOnlyFiles(root):
	for name in REF_ONLY_FILES:
		if (root / name).is_file():
			yield Path(name)


def loadSnapshot(root):
	try:
		return json.loads((root / SNAPSHOT).read_text(encoding="utf-8")).get("entries", {})
	except (OSError, ValueError):
		return {}


def writeSnapshot(root, entries):
	path = root / SNAPSHOT
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(snapshotText(entries), encoding="utf-8")


def scanOrExit(root):
	"""The Inventory run on root; exit 2 with the message for a scanned homepath that can't be read as data."""
	try:
		return Inventory(root).run()
	except LayoutError as error:
		print(f"config-inventory: {error}", file=sys.stderr)
		raise SystemExit(2) from error


def writeOrRefuse(root, current, new, gone, allowNew):
	"""--write-snapshot: refused while it would add entries without --allow-new; else the snapshot is written."""
	if new and not allowNew:
		print("refused: entries the snapshot lacks (fix them, or pass --allow-new with a reason):", *new, sep="\n  ")
		return 1
	writeSnapshot(root, current)
	print(f"snapshot written: {len(flatten(current))} entries ({len(new)} added, {len(gone)} removed)")
	return 0


def printDiff(new, gone):
	for title, rows in (("new (not in the snapshot)", new), ("gone (rerun with --write-snapshot)", gone)):
		if rows:
			print(f"{title}:", *rows, sep="\n  ")


def printSummary(entries, current):
	print("totals:", json.dumps(countsByCategory(current), sort_keys=True))
	print("references checked:", json.dumps(byToken(entries.get("ref_checked", {})), sort_keys=True))
	print("references not checked (--report: ref_unchecked):",
		json.dumps(byToken(entries.get("ref_unchecked", {})), sort_keys=True))
	for name, reasons in sorted(entries.get("ref_skipped", {}).items()):
		for reason in reasons:
			print(f"skipped: {name} {reason}")


def main(argv=None):
	parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
	parser.add_argument("--root", default=str(homepath.HOME_ROOT), help="the ~/.claude tree to scan")
	parser.add_argument("--report", action="store_true", help="print every category as JSON, report-only ones too")
	parser.add_argument("--write-snapshot", action="store_true")
	parser.add_argument("--allow-new", action="store_true", help="let --write-snapshot add entries")
	args = parser.parse_args(argv)
	root = Path(args.root).resolve()
	inv = scanOrExit(root)
	entries = inv.scope.entries
	if args.report:
		print(json.dumps(entries, indent=1, sort_keys=True, ensure_ascii=False))
		return 0
	current = enforced(entries)
	banned = forbidden(current, inv.scope.forbidden)
	if banned:
		print(f"refused: categories with no accepted debt ({homeconfig.where(PATH_RULES)} forbidden_categories); "
			"fix them, --allow-new can't accept them:", *[r[:-5] for r in compare(banned, {})[0]], sep="\n  ")
		return 1
	new, gone = compare(current, loadSnapshot(root))
	if args.write_snapshot:
		return writeOrRefuse(root, current, new, gone, args.allow_new)
	printDiff(new, gone)
	printSummary(entries, current)
	return 1 if new or gone else 0


if __name__ == "__main__":
	sys.exit(main())
