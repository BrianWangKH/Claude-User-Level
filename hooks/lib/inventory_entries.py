"""The findings of the config inventory: the Scope one scan writes to (counts per category, file and token, plus the
settings facts and tree checks the scan reads), and the snapshot's comparison and text. Pure: plain dicts and sets in,
plain data out. The reads of the tree and of the snapshot file stay in hooks/tools/config-inventory.py."""
import json
from pathlib import Path

SNAPSHOT = Path("hooks") / "tests" / "config-inventory.snapshot.json"
# The tool's own file: not scanned (its patterns are full of example paths), but its joins and imports are checked.
SELF = Path("hooks") / "tools" / "config-inventory.py"
# Its test (not included in the public version) writes fake trees whose paths are meant not to exist here.
SELF_TEST = Path("hooks") / "tests" / "test_config_inventory.py"
ENFORCED = ("config_ref", "home_path", "env_read", "env_set", "fallback", "literal", "static_value", "missing_ref")
# The shell's own variables: never an environment name of the home.
SHELL_BUILTINS = {"IFS", "PWD", "OLDPWD", "RANDOM", "LINENO"}
SNAPSHOT_COMMENT = ("Accepted differences of the home config inventory, written by hooks/tools/config-inventory.py "
	"--write-snapshot; the test suite fails on any difference. Adding needs --allow-new and a "
	"reason in the commit.")


class Scope:
	"""What one scan reads and writes. The tool fills the settings facts and injects the tree checks: exists, isFile and
	isDir take a posix path under the tree, gitignored takes one and says whether git ignores it."""

	def __init__(self):
		self.entries = {}
		self.configNames = set()
		self.defaults = {}
		self.keys = set()
		self.generated = {}
		self.homeModules = set()
		self.homeSearch = []
		self.homeRef = None
		self.runtimeTops = set()
		self.historyFiles = []
		self.thirdParty = set()
		self.absentPaths = set()
		self.forbidden = []
		self.exists = self.isFile = self.isDir = self.gitignored = None

	def add(self, category, rel, token, n=1):
		bucket = self.entries.setdefault(category, {}).setdefault(str(rel), {})
		bucket[token] = bucket.get(token, 0) + n

	def unchecked(self, rel, reason):
		self.add("ref_unchecked", rel, reason)

	def env(self, rel, category, name, inTests):
		"""Environment variables. Tests setting variables for their subprocesses aren't settings: report-only test_env_set."""
		if name in SHELL_BUILTINS:
			return
		self.add("test_env_set" if inTests and category == "env_set" else category, rel, name)

	def number(self, rel, value, category, lineno):
		"""A number that equals a meaningful value of a home settings file (a second copy), unless its line is generated."""
		keys = self.defaults.get(value)
		if keys and lineno not in self.generated.get(rel.as_posix(), ()):
			self.add(category, rel, f"{value} = {', '.join(keys)}")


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


def snapshotText(entries):
	"""The snapshot file's text for the entries."""
	data = {"_comment": SNAPSHOT_COMMENT, "entries": entries}
	return json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def byToken(files):
	"""token -> total count over files."""
	totals = {}
	for tokens in files.values():
		for token, n in tokens.items():
			totals[token] = totals.get(token, 0) + n
	return totals


def countsByCategory(entries):
	return {c: sum(n for tokens in files.values() for n in tokens.values()) for c, files in entries.items()}
