"""The red check of a language that is not pytest's: everything about it is in the red_check_* settings of its profile
(topic_language.py; docs/customization.md, "Add a language", says what each one is).

1. Which cases did qa's change touch (changedCases). A tool lists the cases of the changed test files, each with its groups,
   title and lines: the language's own red_check_list_command, else lint-gate's grammars (`lint-gate cases`) with the names in
   red_check_case_names and red_check_group_names. readCases checks both in the same way. A case is touched when an added or
   changed line, or the place of a removed one, is in its lines. Code the cases share touches none, as with pytest.
2. Is each of them red on the base commit (scanRed). red_check_command runs once for each test file, in the copy and the sandbox
   of red_check.py with the language's packages (packages.py). Every selected case needs a result: failed by an assertion
   (red_check_assertion_pattern matches each message) is red, passed is green, anything else and no result is an error.
   Results of other cases are not judged. What follows from them is the same as for pytest (red_check.resultFrom).
3. Can a green case fail (Runs): the same run with a mutant of the code reviewer in the copy, for green_proof.py.

A case's id is path::group::title. An id a file declares twice, or a result that fits two cases, is an error when a selected
case is concerned: nothing tells whose result it is. In Go the result of a suite's method (testify) is TestX/method, X the
suite's type: another function that runs the suite gives no result that can be told from another suite's. A part of a title only the run knows (${x}, %s, $name) fits any text.

Without red-check settings, without a way to list the cases, or without a program of the commands on this machine there is no
check: Skipped, a warning the run shows. Settings that cannot be used are an error.
"""

import contextlib
import json
import os
import re
import shutil
import tempfile
from functools import cache, partial
from typing import NamedTuple

from driver import adapter, config, given_programs, packages, project_test_command, red_check, role_limits, static_gate
from driver.gate_report import problemText
from driver.red_check import ERROR, PASSED, RED, SKIPPED, NoVerdict, RedError, RedResult, textOf

PREFIX = "red_check_"
PYTEST, GO = "pytest", "go"  # red_check_report
FAILED = "failed"
STATUSES = {"passed": PASSED, "pass": PASSED, "failed": FAILED, "fail": FAILED,
	**dict.fromkeys(("skipped", "skip", "pending", "todo", "disabled"), SKIPPED)}  # jest's and go's names
JUNIT_OUTCOMES = {"failure": FAILED, "error": ERROR, "skipped": SKIPPED}
RUN_PART = re.compile(r"\$\{[^}]*\}|%[a-zA-Z#%$]|\$[\w.#]+")
TERMINAL_CODE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class Skipped(Exception):
	"""There is no check for this language here: the text is the warning."""


class Case(NamedTuple):
	path: str
	groups: tuple
	title: str
	lines: tuple  # (first, last) of each part, 1-based

	@property
	def ident(self):
		return "::".join([self.path, *self.groups, self.title])


class Result(NamedTuple):
	status: str
	groups: tuple
	title: str
	messages: tuple
	line: int = None  # None when the report has none
	goName: str = None  # TestX/a/b


# ---- settings

def isTexts(value):
	return isinstance(value, list) and value != [] and all(isinstance(item, str) and item for item in value)


def isPattern(value):
	with contextlib.suppress(re.error):
		return isinstance(value, str) and value != "" and re.compile(value) is not None
	return False


def runsOneFile(value):
	return isTexts(value) and any("{file}" in item or "{directory}" in item for item in value)


KINDS = {  # a setting without its prefix: (check, what it must be)
	"report": (lambda value: isinstance(value, str) and value in READERS, "jest, go or junit"),
	"command": (runsOneFile, "a list of strings with {file} or {directory}"),
	"assertion_pattern": (isPattern, "a regular expression"),
	"list_command": (isTexts, "a list of strings"),
	"case_names": (isPattern, "a regular expression"),
	"group_names": (isPattern, "a regular expression"),
}
NEEDED = ("report", "command", "assertion_pattern")


def isPytest(language):
	return language.profile.get(PREFIX + "report") == PYTEST


def settingsOf(language):
	"""The red-check settings of a topic_language.Language without their prefix, with its extensions and failed_exit_codes."""
	found = {key[len(PREFIX):]: value for key, value in language.profile.items() if key.startswith(PREFIX)}
	if "list_command" not in found and "case_names" not in found:
		raise Skipped(textOf("driver_red_check_no_settings_text").format(language=language.name))
	shared = {key: language.profile.get(key, []) for key in ("extensions", "failed_exit_codes")}
	problems = problemsOf(found) + ([] if isTexts(shared["extensions"]) else ["extensions must be a list of strings"])
	if problems:
		raise RedError(f"languages.{language.name} (home profile and {textOf('driver_quality_config_file')} at the base commit): "
			+ "; ".join(problems))
	return {**found, **shared}


def problemsOf(found):
	return [f"{PREFIX}{key} is no setting" for key in found if key not in KINDS] + [
		f"{PREFIX}{key} must be {text}" for key, (isRight, text) in KINDS.items()
		if (key in found or key in NEEDED) and not isRight(found.get(key))]


# ---- the cases of a file

def caseOf(one, lengths):
	"""The Case of one entry of a list; lengths: {path: line count} of the files asked for. ValueError says what is wrong."""
	one = one if isinstance(one, dict) else {}
	path, groups, title, lines = one.get("file"), one.get("groups", []), one.get("title"), one.get("lines")
	length = lengths.get(str(path))
	if length is None:
		raise ValueError(f"file is {path!r}, which was not asked for")
	if not isTexts([title]) or groups != [] and not isTexts(groups):
		raise ValueError("title must be a text and groups a list of texts")
	if not isinstance(lines, list) or not lines or not all(isRange(pair, length) for pair in lines):
		raise ValueError(f"lines must be a list of [first, last] in the file's 1 to {length}")
	return Case(path, tuple(groups), title, tuple(map(tuple, lines)))


def isRange(pair, length):
	return isinstance(pair, list) and len(pair) == 2 and all(type(line) is int for line in pair) and 1 <= pair[0] <= pair[1] <= length


def readCases(text, copy, paths, source):
	"""The Cases in text, what source (a setting or the gate) printed for paths."""
	lengths = {}
	for path in paths:
		with open(os.path.join(copy, path), "rb") as handle:
			lengths[path] = handle.read().count(b"\n") + 1
	try:
		listed = json.loads(text)["cases"]
	except (ValueError, KeyError, TypeError) as error:
		raise RedError(f"{source} printed no JSON object with cases: {text.strip()[:200]!r}") from error
	if not isinstance(listed, list):
		raise RedError(f"{source}: cases is no list")
	try:
		return [caseOf(one, lengths) for one in listed]
	except ValueError as error:
		raise RedError(f"{source}: a case is wrong: {error}") from error


def isTouched(case, hunks):
	"""hunks: red_cases.hunksOf, None for a new file."""
	return hunks is None or any(first <= start + count - 1 and start <= last if count else first <= start < last
		for start, count in hunks for first, last in case.lines)


# ---- a run in the copy

def toolPrograms():
	"""The programs a command can name: home.json toolchains.tools (local.json applied); {uv} is the one the driver runs."""
	qg = project_test_command.hookLibrary()
	return {**qg.toolPrograms(qg.homeconfig.load("toolchains")), "uv": config.driverUvCommand()[0]}


def programsOf(settings):
	"""{name: path} of the tools the language's commands name. One that is not on PATH is a Skipped."""
	qg, tools, found = project_test_command.hookLibrary(), toolPrograms(), {}
	for key, known in (("command", {"file", "directory", "names", "report"}), ("list_command", {"files"})):
		for name in sorted(set().union(*map(qg.placeholderNames, settings.get(key, []))) - known):
			if name not in tools:
				raise RedError(f"{PREFIX}{key} names an unknown placeholder {{{name}}}")
			try:
				found[name] = qg.toolPath(name, tools[name], PREFIX + key)
			except qg.ToolMissing as error:
				raise Skipped(textOf("driver_red_check_no_tool_text").format(tool=tools[name])) from error
			except qg.homeconfig.ConfigError as error:
				raise RedError(str(error)) from error
	return found


class Copy:
	"""The base commit with the topic's test files and the language's packages, and what runs in it."""

	def __init__(self, directory, files, settings, programs, run, prefix=()):
		self.directory, self.files, self.settings, self.programs, self.run = directory, files, settings, programs, run
		self.prefix = prefix  # arguments in front of the test command
		self.reportPath = os.path.join(directory, textOf("driver_red_check_report_file_name"))

	def cases(self, paths):
		"""Every Case of paths."""
		if "list_command" in self.settings:
			return self.listed(paths)
		options = [("--case-names", self.settings.get("case_names")), ("--group-names", self.settings.get("group_names"))]
		options += [("--target", path) for path in paths]
		argv = [static_gate.binaryPath(), "cases", *(part for option in options if option[1] for part in option)]
		try:
			done = adapter.runGateProcess(argv, self.directory)
		except OSError as error:
			raise RedError(textOf("driver_red_check_rebuild_text").format(reason=error)) from error
		if done.returncode != 0:
			reason = problemText(done)
			raise RedError(textOf("driver_red_check_rebuild_text").format(reason=reason) if "unknown gate" in reason else reason)
		return readCases(done.stdout, self.directory, paths, "lint-gate cases")

	def listed(self, paths):
		"""cases by the language's own command."""
		key, command = f"{PREFIX}list_command", self.settings["list_command"]
		changed = [item for item in command if os.path.normpath(item) in self.files]
		if changed:
			raise RedError(f"{key} runs {', '.join(changed)}, which the topic changes: keep it outside the test paths")
		qg = project_test_command.hookLibrary()
		argv = [part for item in command for part in (paths if item == "{files}" else [qg.expand(item, self.programs)])]
		code, stdout, stderr = self.run(argv, self.directory)
		if code != 0:
			raise RedError(f"{key} exited {code}: {(stderr or stdout).strip()[-400:]}")
		return readCases(stdout, self.directory, paths, key)

	def results(self, path, cases):
		"""(Results, what the runner said when it is no result) of the test command for cases, all of the file path."""
		names = "|".join(dict.fromkeys(".*" if case.groups else re.escape(case.title) for case in cases))
		values = {"file": path, "directory": os.path.dirname(path) or ".", "names": names, "report": self.reportPath}
		if os.path.lexists(self.reportPath):
			os.remove(self.reportPath)
		argv = project_test_command.hookLibrary().expand(self.settings["command"], {**self.programs, **values})
		code, stdout, stderr = self.run([*self.prefix, *argv], self.directory)
		tail = (stderr or stdout).strip()[-400:]
		if code not in (0, *self.settings["failed_exit_codes"]):
			raise NoVerdict(f"the test command exited {code}: {tail}")
		try:
			results, said = READERS[self.settings["report"]](self.reportPath, stdout)
		except RedError as error:
			raise NoVerdict(f"{error}; the test command exited {code}: {tail}") from error
		return results, said or tail


@contextlib.contextmanager
def copied(cwd, base, files, language, edit=None, prefix=(), runner=None, limitsFor=None):
	"""The Copy of one topic. The packages are put there before its first command: lint-gate needs none. edit, prefix: as in
	red_check.Check. runner, limitsFor: injected for tests, as in red_check.scanRed."""
	settings = settingsOf(language)
	programs = programsOf(settings)
	granted = config.driverValue("driver_red_check_tool_read_paths")
	reads = [path for name in programs for path in granted.get(name, [])]
	with role_limits.gateLimits(cwd, limitsFor) as limits:
		directory = os.path.realpath(tempfile.mkdtemp(prefix=textOf("driver_red_check_copy_prefix"), dir=limits.env["TMPDIR"]))
		try:
			held = red_check.materialize(cwd, base, directory, [red_check.validFile(rel) for rel in files], None)
			if edit is not None:
				edit(directory)
			place = cache(partial(packages.place, cwd, directory, language, files, tracked=False))

			def run(argv, folder):
				place()
				return red_check.invoke(argv, folder, limits, runner or partial(red_check.runSandboxed, reads=reads))

			with given_programs.placed(directory, given_programs.programsAt(held)):
				yield Copy(directory, files, settings, programs, run, prefix)
		finally:
			shutil.rmtree(directory, ignore_errors=True)


# ---- the reports: (report file, stdout) -> (Results, what the runner said about a file without results)

def jestResults(reportPath, _stdout):
	"""Jest's --json (Vitest's json reporter writes the same)."""
	try:
		suites = json.loads(red_check.reportBytes(reportPath))["testResults"]
	except (OSError, ValueError) as error:
		raise RedError(f"no readable report at {reportPath}: {error}") from error
	results = [Result(STATUSES.get(case["status"], case["status"]), tuple(case["ancestorTitles"]), case["title"],
		tuple(case.get("failureMessages") or ()), (case.get("location") or {}).get("line"))
		for suite in suites for case in suite["assertionResults"]]
	return results, " ".join(suite.get("message") or "" for suite in suites)


def goResults(_reportPath, stdout):
	"""`go test -json`. TestX of TestX/a only holds TestX/a: it counts when it was skipped, or failed while no part of it did."""
	output, ended = {}, {}
	for line in stdout.splitlines():
		event = json.loads(line) if line.startswith("{") else {}
		name = event.get("Test", "")
		output[name] = output.get(name, "") + event.get("Output", "")
		if name and event.get("Action") in STATUSES:
			if name in ended:
				raise RedError(f"two tests of the package are named {name}")
			ended[name] = STATUSES[event["Action"]]

	def onlyHolds(name):
		inner = [status for other, status in ended.items() if other.startswith(name + "/")]
		return bool(inner) and (ended[name] == PASSED or ended[name] == FAILED and FAILED in inner)

	results = [Result(ended[name], (), name.split("/")[0], (output[name],), goName=name) for name in ended if not onlyHolds(name)]
	return results, output.get("", "")


def junitResults(reportPath, _stdout):
	"""JUnit XML: the names of a testcase's testsuites are its groups."""
	def under(node, groups):
		for child in node:
			if child.tag == "testsuite":
				yield from under(child, (*groups, child.get("name", "")))
			elif child.tag == "testcase":
				outcomes = red_check.junitOutcomes(child)
				status = JUNIT_OUTCOMES[outcomes[0].tag] if outcomes else PASSED
				yield Result(status, groups, child.get("name", ""), tuple(f"{one.get('message', '')}\n{one.text or ''}" for one in outcomes))

	return list(under(red_check.reportTree(reportPath), ())), ""


READERS = {"jest": jestResults, GO: goResults, "junit": junitResults}


# ---- the verdict

def isNamed(title, reported):
	"""Whether a title of the source can be the reported one."""
	return title == reported or re.fullmatch(".*".join(map(re.escape, RUN_PART.split(title))), reported, re.DOTALL) is not None


def fits(case, result):
	if result.line is not None and not any(first <= result.line <= last for first, last in case.lines):
		return False
	if result.goName is not None and case.groups:  # a method of a suite: TestUserSuite/TestMethod of UserSuite
		suite, *inner = result.goName.split("/")
		return suite.lower() == f"test{case.groups[-1]}".lower() and inner[:1] == [case.title]
	names, reported = (*case.groups, case.title), (*result.groups, result.title)
	return len(names) <= len(reported) and all(map(isNamed, names, reported[-len(names):]))


def ownersOf(result, declared, wanted):
	"""The ids of wanted that result belongs to: one, the nearest (the case with the most groups, then with the very title). In go a
	method's result is also the one of the function that runs its suite."""
	if result.goName is not None:
		return {case.ident for case in declared if fits(case, result)} & wanted
	near = [(len(case.groups), case.title == result.title, case.ident) for case in declared if fits(case, result)]
	owners = {ident for *rank, ident in near if tuple(rank) == max(near)[:2]}
	if len(owners) > 1 and owners & wanted:
		raise RedError(f"the result {result.title!r} can be any of {', '.join(sorted(owners))}: rename them apart")
	return owners & wanted


def judged(result, pattern):
	""""" for a red result, else why it is none."""
	texts = [TERMINAL_CODE.sub("", text) for text in result.messages]
	if result.status == FAILED and texts and all(re.search(pattern, text, re.MULTILINE) for text in texts):
		return ""
	shown = " ".join(" ".join(texts).split())[:textOf("driver_red_check_detail_max_chars")]
	if result.status == SKIPPED:
		return textOf("driver_red_check_skipped_case_text").format(reason=shown or "no reason given")
	return f"{result.status}, but not by an assertion: {shown or 'the report gives no message'}"


def resultsOf(copy, declared, wanted):
	"""({id: its Results} of the ids wanted, what the runner said); declared: every case of their file."""
	idents = [case.ident for case in declared]
	twice = [ident for ident in wanted if idents.count(ident) != 1]
	if twice:
		raise RedError(f"{', '.join(twice)}: the test file must have exactly one case of that name to tell its result: rename them apart")
	results, said = copy.results(declared[0].path, [case for case in declared if case.ident in wanted])
	found = {ident: [] for ident in wanted}
	for result in results:
		for owner in ownersOf(result, declared, set(wanted)):
			found[owner].append(result)
	return found, " ".join(TERMINAL_CODE.sub("", said).split())[-400:]


def endedIn(copy, declared, wanted):
	"""{id: {instance: (verdict, detail)}} of the ids wanted, all of one file. An instance is named id, or id[name] when the report's
	name is another (red_check.casesOf reads this); a repeated name gets a number, so that no result hides another."""
	found, said = resultsOf(copy, declared, wanted)
	ended = {}
	for ident, own in found.items():
		ended[ident] = {}
		for result in own:
			name = result.goName or result.title
			shown = ident if ident.endswith(f"::{name}") else f"{ident}[{name}]"
			while shown in ended[ident]:
				shown = f"{ident}[{name} #{len(ended[ident]) + 1}]"
			ended[ident][shown] = verdictOf(result, copy.settings["assertion_pattern"])
		if not own:
			ended[ident][ident] = ERROR, f"no result in the report ({said})"
	return ended


def verdictOf(result, pattern):
	if result.status == PASSED:
		return PASSED, ""
	problem = judged(result, pattern)
	return (ERROR, problem) if problem else (RED, "")


class Runs:
	"""The runs of a topic's cases on the base commit (green_proof.runsOf). files: the topic's test files. injected: copied's."""

	def __init__(self, cwd, base, files, language, **injected):
		self.cwd, self.copied = cwd, partial(copied, cwd, base, files, language, **injected)

	def lines(self, cases):
		"""{id: its first line} of those cases the topic still has."""
		paths = [path for path in pathsOf(cases) if os.path.isfile(os.path.join(self.cwd, path))]
		if not paths:
			return {}
		with self.copied() as copy:
			first = {case.ident: case.lines[-1][0] for case in copy.cases(paths)}  # a table of its group comes before it
		return {case: first[case] for case in dict.fromkeys(cases) if case in first}

	def verdicts(self, cases, edit=None, prefix=()):
		"""{id: {instance: (verdict, detail)}} of one run of cases."""
		ended = {}
		with self.copied(edit=edit, prefix=prefix) as copy:
			declared = copy.cases(pathsOf(cases))
			for path in pathsOf(cases):
				ended.update(endedIn(copy, [case for case in declared if case.path == path],
					[case for case in cases if case.split("::")[0] == path]))
		return {case: ended[case] for case in cases}


def pathsOf(cases):
	return list(dict.fromkeys(case.split("::")[0] for case in cases))


def changedCases(cwd, base, files, language, hunks, **injected):
	"""The ids of the cases the change touches. files: the topic's test files; hunks: {changed test file: red_cases.hunksOf}.
	Raises Skipped, and RedError for anything else that goes wrong."""
	if not hunks:
		return []
	try:
		with copied(cwd, base, files, language, **injected) as copy:
			return list(dict.fromkeys(case.ident for case in copy.cases(list(hunks)) if isTouched(case, hunks[case.path])))
	except (Skipped, RedError):
		raise
	except Exception as error:
		raise RedError(f"{type(error).__name__}: {error}") from error


def scanRed(cwd, base, files, cases, language, **injected):
	"""red_check.scanRed for a topic_language.Language: the home's own check of pytest, or this module's."""
	if isPytest(language):
		return red_check.scanRed(cwd, base, files, cases, textOf("driver_minor_fix_coverage_language"))
	try:
		verdicts = Runs(cwd, base, files, language, **injected).verdicts(list(dict.fromkeys(cases)))
		return red_check.resultFrom(verdicts, "driver_red_check_language_pass_text")
	except Skipped as skipped:
		return RedResult(SKIPPED, str(skipped))
	except Exception as error:  # fail closed: any failure here is an error, never a pass
		return RedResult(ERROR, f"{textOf('driver_red_check_error_prefix')}{type(error).__name__}: {error}")
