"""Which marked tests of a topic need the person's approval and a run in their environment: one function, requiredRuns, decides
it for the qa round, the gate before the merge, the run and the merge check.

It compares two git trees, the base commit and the topic's content, and reads nothing from the worktree. Per declared kind
(environment_config) it gives a row, and the row says what is needed:

| row | the topic                                                     | sides           | approval                    |
|-----|---------------------------------------------------------------|-----------------|-----------------------------|
| 1   | adds a marked test                                            | base, candidate | for these cases             |
| 2   | changes a marked test or something it depends on              | base, candidate | for these cases             |
| 3   | changes only product files these tests are about              | candidate       | the definition the base has |
| 4   | none of these                                                 | none            | none                        |

A marked test of the base that the topic deletes, unmarks, renames or gives to another kind is a removal from its kind. No row
covers it, as there is nothing left to run: it needs the person's approval in any row, for the test ids and the blobs of their
files. A rename is a removal and a new case.

A kind's row is the smallest of its cases. Rows 1 and 2 are enforced (ENFORCED_ROWS). Row 3 is named only.

A marked test depends on its own file, every test file it imports (through others too), each conftest.py and runner file in a
directory above one of these, the files the kind's command names (the requirements) and the kind's own section. Files are
matched to an import by the end of their path, so a name two files share counts for both. An import that can't be worked out
makes every test file a dependency. The test files are those of the guard file at the base (tests), as in the red check.

The mark is `@pytest.mark.<marker>` on a test function or class, or in a `pytestmark` of the module or class, read with ast: no
test code runs. A mark on one parameter, through a variable or computed is not seen: such a test is an unmarked one.

A request() is what an approval is bound to: the kind and its hash, the cases, the removed tests, and "mode blob" of every test file the topic
changes and of every changed dependency ("absent" for a removed one).

Needs.refusal() says why a topic's tests can't be judged although they must run: it changes a runner file outside the protected
paths, or a source of a built program the sandbox is given. That program comes from the home, not from the topic, so a run would
show an older build. The sources are the crate of the program and the crates it depends on by path, as the base has them.
"""

import ast
import posixpath
import tomllib
from typing import NamedTuple

from driver import config, environment_config, git, path_rules, red_cases, verification_modes
from driver.environment_config import EnvironmentFault

NEW, CHANGED, RELATED, UNRELATED = 1, 2, 3, 4
SIDES_OF = {NEW: list(verification_modes.SIDES), CHANGED: list(verification_modes.SIDES),
	RELATED: [verification_modes.CANDIDATE], UNRELATED: []}
ENFORCED_ROWS = (NEW, CHANGED)
ABSENT = "absent"
MARKS_NAME, PLUGINS_NAME = "pytestmark", "pytest_plugins"
IMPORT_CALLS = {"import_module", "__import__"}


class Run(NamedTuple):
	"""What one kind needs for a topic."""
	kind: str
	kindSha256: str
	row: int
	sides: list
	cases: list
	rows: dict  # each case's own row
	files: dict  # path -> "mode blob" or ABSENT
	removed: list  # tests of the base with this kind's mark that no longer have it in the topic
	exitCodes: dict  # verdict -> the exit codes of the kind's command that say it

	@property
	def tested(self):
		"""Whether cases must run in the environment."""
		return self.row in ENFORCED_ROWS

	@property
	def required(self):
		"""Whether the person must approve something."""
		return self.tested or bool(self.removed)

	def request(self):
		"""Without a case to run the row is the last one: a change of the implementation is no change of a removal."""
		row, cases = (self.row, self.cases) if self.tested else (UNRELATED, [])
		return {"kind": self.kind, "kind_sha256": self.kindSha256, "cases": cases, "removed": self.removed, "files": self.files,
			"row": row, "sides": SIDES_OF[row], "exit_codes": self.exitCodes}


class Needs(NamedTuple):
	kinds: dict  # name -> environment_config.Kind
	runs: dict  # name -> Run
	runnerFiles: list  # changed runner files outside the protected paths: a topic with one can't be judged
	programFiles: list = []  # changed sources of the built programs the tested kinds are given: the same

	def required(self):
		return {name: run for name, run in self.runs.items() if run.required}

	def tested(self):
		return {name: run for name, run in self.runs.items() if run.tested}

	def refusal(self):
		"""Why the tests that must run can't be judged, "" when they can."""
		if not self.tested():
			return ""
		if self.runnerFiles:
			return config.driverValue("driver_environment_runner_files_text").format(files=", ".join(self.runnerFiles))
		if self.programFiles:
			return config.driverValue("driver_environment_program_files_text").format(files=", ".join(self.programFiles))
		return ""


class Tree:
	"""The files of one commit or tree, by git's object store."""

	def __init__(self, cwd, name):
		self.cwd, self.name, self.texts = cwd, name, {}
		self.files = {}
		for line in git.git(cwd, "ls-tree", "-r", "-z", name).split("\0"):
			if line:
				entry, path = line.split("\t", 1)
				mode, _, blob = entry.split()
				self.files[path] = f"{mode} {blob}"

	def text(self, path):
		if path not in self.texts:
			self.texts[path] = git.git(self.cwd, "cat-file", "blob", self.files[path].split()[1])
		return self.texts[path]

	def naming(self, words):
		"""The files that hold one of words."""
		done = git.run(self.cwd, "grep", "-l", "-z", "-F", *(part for word in words for part in ("-e", word)), self.name, text=True)
		if done.returncode not in (0, 1):  # 1: no file
			raise git.GitError(f"git grep failed in {self.cwd}: {done.stderr.strip()}")
		return [line.removeprefix(self.name + ":") for line in done.stdout.split("\0") if line]


# ---- the marks

def markNames(nodes):
	"""The names of the plain pytest marks among expression nodes: pytest.mark.<name>, or a call of it."""
	found = set()
	for node in nodes:
		target = node.func if isinstance(node, ast.Call) else node
		if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Attribute) and target.value.attr == "mark"
				and isinstance(target.value.value, ast.Name) and target.value.value.id == "pytest"):
			found.add(target.attr)
	return found


def assigned(body, name):
	"""The expressions assigned to name in a module's or class's body, the items of a list or tuple one by one."""
	found = []
	for node in body:
		if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets):
			found += node.value.elts if isinstance(node.value, (ast.List, ast.Tuple)) else [node.value]
	return found


def parsed(path, source):
	try:
		return ast.parse(source, filename=path)
	except (SyntaxError, ValueError) as error:
		raise EnvironmentFault(f"{path} can't be read as Python: {error}") from error


def markedIn(path, source, markers):
	"""{case id: kind} of the tests of a module that carry one of markers ({marker: kind}). A test with two is a fault."""
	module = parsed(path, source)
	onModule = markNames(assigned(module.body, MARKS_NAME))
	found = {}
	for case, owners in red_cases.testsOf(path, module):
		marks = onModule.union(*(markNames(node.decorator_list) for node in owners),
			*(markNames(assigned(node.body, MARKS_NAME)) for node in owners if isinstance(node, ast.ClassDef)))
		kinds = sorted(markers[mark] for mark in marks if mark in markers)
		if len(kinds) > 1:
			raise EnvironmentFault(f"{case} has the marks of two kinds: {', '.join(kinds)}")
		if kinds:
			found[case] = kinds[0]
	return found


def isTestSource(path, guard, extensions):
	return path.endswith(tuple(extensions)) and path_rules.matchesAny(path, guard["tests"])


def markedTests(tree, kinds, guard):
	"""{case id: kind} of every marked test in the protected test files of a tree."""
	found = {}
	markers = {kind.marker: name for name, kind in kinds.items()}
	extensions = {extension for kind in kinds.values() for extension in kind.extensions}
	for path in sorted(tree.naming(markers)):
		if isTestSource(path, guard, extensions):
			found.update(markedIn(path, tree.text(path), markers))
	return found


# ---- the dependencies

def importsOf(path, source):
	"""(the dotted names the module may import, whether every import could be worked out). A relative one is given as the path
	from the root. The parents of a name count too: importing it runs them."""
	names, module = set(), parsed(path, source)
	named = [*assigned(module.body, PLUGINS_NAME)]  # the expressions that name a module at run time
	for node in ast.walk(module):
		if isinstance(node, ast.Import):
			names.update(alias.name for alias in node.names)
		elif isinstance(node, ast.ImportFrom):
			names.update(namesFrom(path, node))
		elif isImportCall(node):
			named.append(node.args[0] if node.args else None)
	texts = [node.value.lstrip(".") for node in named if isinstance(node, ast.Constant) and isinstance(node.value, str)]
	return withParents(names.union(texts)), len(texts) == len(named)


def namesFrom(path, node):
	"""The dotted names of a "from ... import ...": the module and each name in it, which can be a module too."""
	folder = [part for part in posixpath.dirname(path).split("/") if part]
	above = folder[:len(folder) - node.level + 1] if node.level else []
	start = ".".join([*above, *([node.module] if node.module else [])])
	return [start, *(f"{start}.{alias.name}".lstrip(".") for alias in node.names)]


def isImportCall(node):
	return isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) in IMPORT_CALLS


def withParents(names):
	return {".".join(name.split(".")[:count]) for name in names if name for count in range(1, name.count(".") + 2)}


def filesNamed(names, byName):
	"""The files a dotted name can stand for: byName maps a module file's last name to its paths."""
	found = set()
	for name in names:
		stem = name.replace(".", "/")
		for path in byName.get(name.rsplit(".", 1)[-1], ()):
			if any(path == end or path.endswith("/" + end) for end in (stem + environment_config.PYTHON, stem + "/__init__.py")):
				found.add(path)
	return found


def modulesByName(files):
	"""{module name: its files}: a package's file goes by the package's name."""
	found = {}
	for path in files:
		if path.endswith(environment_config.PYTHON):
			folder, name = posixpath.split(path[:-len(environment_config.PYTHON)])
			found.setdefault(posixpath.basename(folder) if name == "__init__" else name, []).append(path)
	return found


class Imports:
	"""Follows the imports of a tree's test files."""

	def __init__(self, tree, guard):
		self.tree = tree
		self.tests = {path for path in tree.files if path_rules.matchesAny(path, guard["tests"])}
		self.byName = modulesByName(tree.files)
		self.runners = config.driverValue("driver_environment_runner_files")

	def above(self, path):
		"""The runner files in the directory of path and in those above it."""
		folder, found = posixpath.dirname(path), set()
		while True:
			found.update(name for name in (posixpath.join(folder, runner) for runner in self.runners) if name in self.tree.files)
			if not folder:
				return found
			folder = posixpath.dirname(folder)

	def closure(self, path):
		"""(the test and runner files the test file path depends on, itself included; the product files these import)."""
		found, products, waiting = set(), set(), [path]
		while waiting:
			current = waiting.pop()
			if current in found:
				continue
			found.add(current)
			waiting += self.above(current)
			if not current.endswith(environment_config.PYTHON):
				continue
			names, known = importsOf(current, self.tree.text(current))
			imported = filesNamed(names, self.byName)
			products |= imported - self.tests
			waiting += imported & self.tests
			if not known:
				found |= {test for test in self.tests if not test.endswith(environment_config.PYTHON)}
				waiting += self.tests
		return found, products - found


# ---- the rows

def changedPaths(cwd, base, tree):
	return [path for path in git.git(cwd, "diff", "--name-only", "--no-renames", "-z", base, tree, "--").split("\0") if path]


def sectionOf(cwd, commit, kind):
	section = environment_config.sectionAt(cwd, commit)
	return section.get(kind) if isinstance(section, dict) else None


class Topic(NamedTuple):
	"""What the topic's content is compared with, shared by the kinds."""
	marked: dict  # case -> kind, in the topic
	before: dict  # the same at the base
	changed: set  # the topic's changed paths
	imports: Imports
	guard: dict


def namedFiles(kind, topic, sectionChanged):
	"""The files the kind itself stands on: what its command names and, when its section changed, the settings file."""
	files = {item for item in kind.command if item in topic.imports.tree.files or item in topic.changed}
	return files | ({config.driverValue("driver_quality_config_file")} if sectionChanged else set())


def boundFiles(topic, touched):
	"""{path: "mode blob"} an approval is bound to: the changed dependencies and every changed protected test path."""
	protected = topic.guard["tests"] + topic.guard["qaConfig"]
	paths = touched | {path for path in topic.changed if path_rules.matchesAny(path, protected)}
	return {path: topic.imports.tree.files.get(path, ABSENT) for path in sorted(paths)}


def changedRows(kind, topic, own, closures, named):
	"""({case: its row}, the changed files behind it) of the cases that are new or changed, or whose dependencies are."""
	rows, files = {}, set()
	for case in own:
		touched = topic.changed & (closures[case.split("::")[0]][0] | named)
		if touched or goneRunner(case, topic.changed, topic.imports):
			files |= touched
			rows[case] = NEW if topic.before.get(case) != kind.name else CHANGED
	return rows, files


def casesOf(kind, marked):
	return [case for case, name in marked.items() if name == kind.name]


def removedCases(kind, topic):
	"""The cases the base marks for kind that the topic does not: gone, unmarked or given to another kind."""
	return sorted(case for case in casesOf(kind, topic.before) if topic.marked.get(case) != kind.name)


def exitCodesOf(kind):
	return {verification_modes.GREEN: config.driverValue("driver_red_check_pass_exit_codes"), verification_modes.RED: kind.failedExitCodes}


def runOf(kind, topic, sectionChanged):
	"""The Run of one kind."""
	own = casesOf(kind, topic.marked)
	closures = {path: topic.imports.closure(path) for path in {case.split("::")[0] for case in own}}
	rows, files = changedRows(kind, topic, own, closures, namedFiles(kind, topic, sectionChanged))
	removed, codes = removedCases(kind, topic), exitCodesOf(kind)
	files |= {case.split("::")[0] for case in removed}
	bound = boundFiles(topic, files) if rows or removed else {}
	if rows:
		row = min(rows.values())
		return Run(kind.name, kind.sha256, row, SIDES_OF[row], sorted(rows), rows, bound, removed, codes)
	cases = relatedCases(kind, topic, own, closures)
	row = RELATED if cases else UNRELATED
	return Run(kind.name, kind.sha256, row, SIDES_OF[row], cases, dict.fromkeys(cases, row), bound, removed, codes)


def relatedCases(kind, topic, own, closures):
	"""All the kind's cases when the topic changes code they are about: what they import, or a path the kind covers."""
	products = set().union(*(found for _, found in closures.values()))
	related = topic.changed & products or any(path_rules.matchesAny(path, kind.covers) for path in topic.changed)
	return sorted(own) if related else []


def goneRunner(case, changed, imports):
	"""Whether the topic removed a runner file above the case's file: the topic's own tree no longer shows it as a dependency."""
	folder = posixpath.dirname(case.split("::")[0])
	return any(path not in imports.tree.files and posixpath.basename(path) in imports.runners
		and (not posixpath.dirname(path) or (folder + "/").startswith(posixpath.dirname(path) + "/")) for path in changed)


def cratesOf(tree, manifest):
	"""The directories of the crate at manifest and of every crate it depends on by path. Empty when the manifest is not there."""
	found, waiting = set(), [manifest]
	while waiting:
		current = waiting.pop()
		folder = posixpath.dirname(current)
		if folder in found or current not in tree.files:
			continue
		found.add(folder)
		crate = tomllib.loads(tree.text(current))
		waiting += [posixpath.normpath(posixpath.join(folder, needed["path"], posixpath.basename(manifest)))
			for part in (crate, *crate.get("target", {}).values()) for table in ("dependencies", "build-dependencies")
			for needed in part.get(table, {}).values() if isinstance(needed, dict) and "path" in needed]
	return found


def changedSources(programs, baseTree, changed):
	"""The changed files of the crates the built programs (environment_config.Program) are made of."""
	crates = set().union(*(cratesOf(baseTree, program.manifest) for program in programs))
	return sorted(path for path in changed if any(path.startswith(folder + "/") for folder in crates))


def testedPrograms(kinds, runs):
	return [program for name, run in runs.items() if run.tested for program in kinds[name].programs]


def requiredRuns(cwd, base, topic):
	"""The Needs of the topic's content (a commit or tree id) against the commit base. Without a declared kind nothing else is
	read. Anything that can't be read or worked out is an EnvironmentFault."""
	kinds = environment_config.kindsAt(cwd, base)
	if not kinds:
		return Needs({}, {}, [])
	try:
		guard = red_cases.testGuard(cwd, base)
		tree, baseTree = Tree(cwd, topic), Tree(cwd, base)
		changed = set(changedPaths(cwd, base, topic))
		imports = Imports(tree, guard)
		content = Topic(markedTests(tree, kinds, guard), markedTests(baseTree, kinds, guard), changed, imports, guard)
		qualityChanged = config.driverValue("driver_quality_config_file") in changed
		runs = {name: runOf(kind, content,
			qualityChanged and sectionOf(cwd, base, name) != sectionOf(cwd, topic, name)) for name, kind in kinds.items()}
		sources = changedSources(testedPrograms(kinds, runs), baseTree, changed)
	except (git.GitError, ValueError) as error:
		raise EnvironmentFault(str(error)) from error
	runners = sorted(path for path in changed if posixpath.basename(path) in imports.runners
		and not path_rules.matchesAny(path, guard["tests"] + guard["qaConfig"]))
	return Needs(kinds, runs, runners, sources)
