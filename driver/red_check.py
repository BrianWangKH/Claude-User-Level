"""The red-check of the minor-fix graph: qa's new or changed test cases run on the unfixed code, where a fix must have a red one.

scanRed copies the base commit into a temporary directory (git archive of the base commit: the object store is read, no
worktree is added and the topic's repo is never written), puts the topic's test files over it (red_cases.topicTestFiles: every
round's, their helpers and data files, and without those the topic removed), and runs the language's test
command (home.json toolchains.languages.<lang>.test, without its fail-fast option) on the listed cases only. The run goes
into the gate sandbox the coverage and test commands use (hooks/lib/qg_common.py sandboxLine, bubblewrap): only the copy and
a private /tmp are writable, no network, a cleared environment, its own process namespace. Inside it the tests are under the
Landlock rules a role is under (landlock.commandPrefix: the configured read paths, the copy, /tmp and the requirements file),
whether a Gate Landlock launcher is pinned or not. The run is in the cgroup scope of the hooks' gates (qg_common.contained):
a kill for memory, a missing report of the scope or a scope that never started is an error. Without the sandbox or the rules
the check is an error, never a run outside them. A copy of a home gets the built programs of this one, read-only
(given_programs.py). The copy lives in a fresh gate directory and is removed on every path. The results come
from the JUnit report the run writes.

This is the check of pytest. A repository that chooses another language (topic_language.py) has red_language.py, which uses the
copy, the sandbox and the report's limits of this module.

Verdict per case: a case that fails by an AssertionError is red, the wanted outcome. A parametrized case is every instance
the report names (test_x[1], test_x[2]); a passing one is named with its parameters. A case that passes on the base (a rewritten
test, a test for behavior the base has) is named in the result's passing: it is not proven yet, and the code reviewer's mutants
have to turn it red (green_proof.py). When no instance at all is red, nothing shows the defect: that is a block, and the names go
back to qa. Only a feature goes on then (nodes.redCheckNode), because a refactoring looks the same. A collection or import error, any other failure, an
error or skip of the case, a missing result, a command that cannot start, an exit code the profile does not name, or a
copy or limits problem is an error: never red and never pass. An error names the type and the first line of the report's
message, because the report is removed with the copy. No test command, or no program for it on PATH, is a skip with the
reason. No case is a skip with the reason too. A reviewer's gap test is not in the list, so it is never required to be red.

The exception type is the JUnit child's type attribute; pytest writes none, so without it the type comes from the last
line of the child's text (driver_red_check_failure_type_pattern), which the red-check's --tb=long guarantees.

Every value (command, drop and extra arguments, exit codes, texts) comes from config/home.json; nothing is hard-coded.
The language is a parameter: this module knows no language. The test command has no time limit: it ends when it ends, or
when the person stops the run.
"""

import io
import os
import pathlib
import re
import shutil
import stat
import tarfile
import tempfile
# nosemgrep: use-defused-xml — readReport rejects document types before this parser sees the JUnit data.
import xml.etree.ElementTree as ElementTree
from typing import NamedTuple

from driver import config, gate_limits, git, given_programs, landlock, project_test_command, role_limits

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"
RED = "red"  # the case failed by an AssertionError on the base: the wanted outcome, internal to scanRed
PASSED = "passed"  # the case passed on the base (its JUnit entry has no failure, error or skip child)
TOOL_PLACEHOLDER = re.compile(r"^\{(\w+)\}$")
MAX_JUNIT_REPORT_BYTES = 16 * 1024 * 1024


class RedResult(NamedTuple):
	status: str
	message: str
	passing: tuple = ()  # the instances that pass on the base (a pass or a block); () otherwise


class RedError(Exception):
	"""A problem that makes the red-check an error (never red, never pass)."""


class NoVerdict(RedError):
	"""The test command started but gave no result to read: it was killed, crashed or wrote no report."""


class Check(NamedTuple):
	"""What one run of the test command is made of. edit(copyDir): a change of the copy before the run, and prefix: arguments in
	front of the command inside the sandbox. Only green_proof.py gives these two; the red-check changes and limits nothing."""
	cwd: str
	base: str
	files: list
	cases: list
	argv: list
	profile: dict
	archiver: object = None
	edit: object = None
	prefix: tuple = ()


def textOf(key):
	return config.driverValue(key)


def testArgvOf(language, tools):
	"""(argv, profile) of the language's test command with its tool placeholders resolved, or (None, None) when the language
	has no test command. tools maps a placeholder name ({uv}) to its program; an unknown placeholder is a RedError."""
	languages = config.loadJson("home.json")["toolchains"]["languages"]
	profile = languages.get(language) if isinstance(languages, dict) else None
	command = profile.get("test") if isinstance(profile, dict) else None
	if not command:
		return None, None
	argv = []
	for item in command:
		match = TOOL_PLACEHOLDER.match(item)
		if match is None:
			argv.append(item)
		elif match.group(1) in tools:
			argv.append(tools[match.group(1)])
		else:
			raise RedError(f"the test command of {language} names an unknown tool {item}")
	return argv, profile


def toolPrograms():
	"""The placeholders of a profile command: {uv} is the uv program the driver runs (local.json pin, else home.json),
	{wheels} the installed wheels' directory."""
	return {"uv": config.driverUvCommand()[0], "wheels": config.wheelsDir()}


def validFile(rel):
	"""A path of the topic's test files relative to the worktree: a plain relative path, no '..'. A helper has any extension."""
	path = pathlib.PurePosixPath(rel)
	if not rel or path.is_absolute() or ".." in path.parts:
		raise RedError(f"{rel!r} is not a relative path in the worktree")
	return rel


def validCase(case, files, extensions):
	"""A case is in one of the files (caseKey), and that file is one of the language."""
	caseKey(case, files)
	rel = case.split("::")[0]
	if not any(rel.endswith(ext) for ext in extensions):
		raise RedError(f"{rel!r} is not a test file of the language (extensions {', '.join(extensions)})")


def caseKey(case, files):
	"""(classname, name) of a pytest node id (path::name, path::Class::name) as the JUnit report names it. The node id's file
	must be one of the files the copy carries."""
	parts = case.split("::")
	if len(parts) < 2 or parts[0] not in files:
		raise RedError(f"case {case!r} is not in a test file of the check: {', '.join(files)}")
	module = parts[0][: -len(os.path.splitext(parts[0])[1])].replace("/", ".")
	return ".".join([module, *parts[1:-1]]), parts[-1]


def archiveOf(cwd, base):
	"""The base commit as a tar archive (git archive reads the object store and writes nothing in the repo)."""
	try:
		done = git.run(cwd, "archive", "--format=tar", base)
	except git.GitError as error:
		raise RedError(f"git archive {base} failed: {error}") from error
	if done.returncode != 0:
		raise RedError(f"git archive {base} failed: {done.stderr.decode('utf-8', 'replace').strip()}")
	return done.stdout


def extractTar(data, dest):
	with tarfile.open(fileobj=io.BytesIO(data)) as archive:
		if hasattr(tarfile, "data_filter"):
			archive.extractall(dest, filter="data")
		else:
			archive.extractall(dest)


def materialize(cwd, base, copyDir, files, archiver):
	"""The copy: the base commit, then the topic's test files over it: a new file is added, a changed one replaced (with its
	mode: a helper may be a program), one the topic removed is removed. A path that goes through a link in the worktree is an
	error: it would copy a file from outside the topic. The files of the base are returned."""
	extractTar((archiver or archiveOf)(cwd, base), copyDir)
	held = [os.path.relpath(os.path.join(folder, name), copyDir) for folder, _, names in os.walk(copyDir) for name in names]
	root = os.path.realpath(cwd)
	for rel in files:
		source, target = os.path.join(cwd, rel), os.path.join(copyDir, rel)
		if os.path.lexists(target):
			os.remove(target)  # never written through: the base may hold a symlink there
		if not os.path.lexists(source):
			continue
		if os.path.realpath(os.path.dirname(source)) != os.path.normpath(os.path.join(root, os.path.dirname(rel))):
			raise RedError(f"{rel} goes through a link in the worktree")
		if os.path.islink(source) or not os.path.isfile(source):
			raise RedError(f"{rel} is not a regular test file in the worktree")
		os.makedirs(os.path.dirname(target), exist_ok=True)
		shutil.copy(source, target)
	return held


def runProcess(argv, cwd, preexec, env, **start):
	"""(returncode, stdout, stderr) of one test command run under preexec with env (no time limit); start: as in
	gate_limits.runGateProcess."""
	done = gate_limits.runGateProcess(argv, cwd, preexec, env, **start)
	return done.returncode, done.stdout, done.stderr


def runSandboxed(argv, cwd, preexec, env, reads=()):
	"""runProcess of argv in the gate sandbox and under the Landlock rules, with cwd (the copy) and its private /tmp the only
	writable directories, contained as the hooks' gate commands are (qg_common.contained: the scope, its report, one test
	process held in the suite ledger). reads: paths the command may read besides the configured ones. env is not passed on: the
	sandbox clears the environment and sets its own. RedError when there is no sandbox or the program cannot start in it, NoVerdict
	when the run is no observation (runOutcome's NoResult)."""
	qg = project_test_command.hookLibrary()
	requirements = str(config.depsDir() / "requirements.txt")
	confined = [*landlock.commandPrefix(config.driverValue("driver_red_check_landlock_python"), cwd, "/tmp", [requirements, *reads]),
		os.path.expanduser(argv[0]), *argv[1:]]
	try:
		with (qg.sandboxLine(confined, cwd, writable=[cwd], readable=[requirements, landlock.RULES_FILE]) as line,
				qg.contained(qg.containment(), line, 1, "red_check.runSandboxed") as run):
			own = run.env or {"PATH": os.environ.get("PATH", os.defpath)}
			clean = [config.driverValue("driver_red_check_env_program"), "-i", *(f"{name}={value}" for name, value in own.items())]
			code, stdout, stderr = runProcess([*clean, *run.command], cwd, preexec, None, passFds=run.passFds, onStarted=run.started)
			outcome = qg.runOutcome(argv[0], code, run.verdict(), stderr[-4000:], line)
	except (qg.SandboxError, qg.NotStarted) as error:
		raise RedError(f"the tests cannot run in the gate sandbox: {error}") from error
	if isinstance(outcome, qg.NoResult):
		raise NoVerdict(f"the tests gave {outcome.describe()}")
	return code, stdout, stderr


def withPackages(argv):
	"""argv with uv told where the test runner comes from (driver_red_check_uv_args after `uv run`): the packages on the
	driver's own PATH are under the home the sandbox hides."""
	if argv[1:2] != ["run"]:
		return argv
	return [*argv[:2], *config.withRequirements(config.driverValue("driver_red_check_uv_args")), *argv[2:]]


def reportArgs(reportPath):
	"""The arguments that make the test runner write its report to reportPath, with the whole traceback in it."""
	return [item.replace("{report}", reportPath) for item in config.driverValue("driver_red_check_extra_args")]


def commandFor(argv, reportPath, cases):
	"""The test command for the listed cases: the profile's command without its drop arguments (the fail-fast option would
	hide the cases behind the first failure), plus the configured extra arguments ({report} is the JUnit file) and the cases."""
	dropped = set(config.driverValue("driver_red_check_drop_args"))
	kept = withPackages([item for item in argv if item not in dropped])
	return [*kept, *reportArgs(reportPath), *cases]


def invoke(argv, copyDir, limits, runner):
	try:
		return runner(argv, copyDir, limits.preexec, {**os.environ, **limits.env})
	except OSError as error:
		raise RedError(f"cannot run {argv[0]}: {error}") from error


def failureType(child):
	"""The exception type of a JUnit failure or error: its type attribute, else the configured pattern on the last line of
	its text; "" when neither names one (an error, never red)."""
	typeName = child.get("type", "")
	if typeName:
		return typeName
	lines = [line.strip() for line in (child.text or "").splitlines() if line.strip()]
	match = re.match(textOf("driver_red_check_failure_type_pattern"), lines[-1]) if lines else None
	return match.group("type") if match else ""


def reportBytes(path):
	"""At most one byte more than the limit of the report. The tests could write anything at path, and this process reads
	outside their sandbox: a link is not followed, a pipe is not waited for, and only a regular file is a report."""
	with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC), "rb") as report:
		if not stat.S_ISREG(os.fstat(report.fileno()).st_mode):
			raise OSError("not a regular file")
		return report.read(MAX_JUNIT_REPORT_BYTES + 1)


def reportTree(path):
	"""The root element of the JUnit report at path."""
	try:
		data = reportBytes(path)
		if len(data) > MAX_JUNIT_REPORT_BYTES:
			raise RedError(f"JUnit report at {path} exceeds {MAX_JUNIT_REPORT_BYTES} bytes")
		if b"<!DOCTYPE" in data.upper():
			raise RedError(f"JUnit report at {path} must not contain a document type")
		# nosemgrep: use-defused-xml-parse — DTDs are rejected above; JUnit needs only ordinary elements and attributes.
		return ElementTree.fromstring(data)
	except (OSError, ElementTree.ParseError) as error:
		raise RedError(f"no readable JUnit report at {path}: {error}") from error


def junitOutcomes(case):
	"""A teardown error must never be hidden behind an assertion failure."""
	outcomes = [child for child in case if child.tag in ("failure", "error", "skipped")]
	if len(outcomes) > 1:
		raise NoVerdict(f"multiple JUnit outcomes for {case.get('name')}")
	return outcomes


def readReport(path):
	"""One unambiguous result per pytest instance, keyed by class and name."""
	results = {}
	for case in reportTree(path).iter("testcase"):
		key = case.get("classname", ""), case.get("name", "")
		if key in results:
			raise NoVerdict(f"duplicate JUnit result for {key}")
		outcome = (PASSED, "", "")
		for child in junitOutcomes(case):
			outcome = (child.tag, failureType(child), child.get("message", ""))
		results[key] = outcome
	return results


def instancesOf(case, files, results):
	"""[(id, result)] of one case: its own entry, or each parametrized instance the report names (the case's id plus the
	instance's parameters). A name that only shares the case's name as a prefix belongs to another test."""
	classname, name = caseKey(case, files)
	opener = name + textOf("driver_red_check_parameter_open")
	return [(case + reported[len(name):], result) for (reportedClass, reported), result in results.items()
		if reportedClass == classname and (reported == name or reported.startswith(opener))]


def classify(result):
	"""(verdict, detail) of one reported result: RED, PASSED, or ERROR with the reason."""
	kind, typeName, message = result
	if kind == PASSED:
		return PASSED, ""
	if kind == "failure" and typeName == textOf("driver_red_check_assertion_type"):
		return RED, ""
	reason = (message.splitlines() or [""])[0][: textOf("driver_red_check_detail_max_chars")]
	if kind == SKIPPED:
		return ERROR, textOf("driver_red_check_skipped_case_text").format(reason=reason or "no reason given")
	return ERROR, f"{kind} {typeName}".strip() + (f": {reason}" if reason else "")


def verdictsOf(case, files, results):
	"""{instance: (verdict, detail)} of one case (instancesOf, classify); a case without a result is an error of its own."""
	return {name: classify(result) for name, result in instancesOf(case, files, results)} or {case: (ERROR, "no result in the report")}


def passText(redCount, passing, key="driver_red_check_pass_text"):
	"""The message of a pass: how many cases are red, and which pass on the base and so wait for a mutant."""
	green = textOf("driver_red_check_green_text").format(cases=", ".join(passing)) if passing else ""
	return textOf(key).format(count=redCount) + green


def casesOf(cases, instances):
	"""The cases that have one of the instances (instancesOf's names), in their order."""
	opener = textOf("driver_red_check_parameter_open")
	return [case for case in cases if any(name == case or name.startswith(case + opener) for name in instances)]


def endedAs(verdicts, wanted):
	"""[(case, instance, detail)] of the instances in {case: {instance: (verdict, detail)}} that ended as wanted."""
	return [(case, name, detail) for case, own in verdicts.items() for name, (verdict, detail) in own.items() if verdict == wanted]


def resultFrom(verdicts, passKey="driver_red_check_pass_text"):
	"""The RedResult of {case: {instance: (verdict, detail)}}, in every language: any error is a RedError, no red instance at all is
	a block, and a pass names the instances that pass on the base."""
	errors = endedAs(verdicts, ERROR)
	if errors:
		raise RedError("; ".join(f"{name}: {detail}" for _, name, detail in errors))
	passing = tuple(name for _, name, _ in endedAs(verdicts, PASSED))
	red = {case for case, _, _ in endedAs(verdicts, RED)}
	if not red:
		return RedResult(BLOCK, textOf("driver_red_check_block_text").format(cases=", ".join(passing)), passing)
	return RedResult(PASS, passText(len(red), passing, passKey), passing)


def resultsOf(check, runner=None, limitsFor=None):
	"""The report of one run (readReport's {(classname, name): result}) of the check's cases in a fresh copy."""
	for case in check.cases:
		validCase(case, check.files, check.profile.get("extensions", []))  # refused before anything runs
	with role_limits.gateLimits(check.cwd, limitsFor) as limits:
		return runCopy(check, runner or runSandboxed, limits)


def runCopy(check, runner, limits):
	copyDir = tempfile.mkdtemp(prefix=textOf("driver_red_check_copy_prefix"), dir=limits.env["TMPDIR"])
	try:
		programs = given_programs.programsAt(materialize(check.cwd, check.base, copyDir, check.files, check.archiver))
		if check.edit is not None:
			check.edit(copyDir)
		reportPath = os.path.join(copyDir, textOf("driver_red_check_report_file_name"))
		command = [*check.prefix, *commandFor(check.argv, reportPath, check.cases)]
		with given_programs.placed(copyDir, programs):
			code, stdout, stderr = invoke(command, copyDir, limits, runner)
		tail = (stderr or stdout or "").strip()[-400:]
		if code not in config.driverValue("driver_red_check_pass_exit_codes") and code not in check.profile.get("failed_exit_codes", []):
			raise NoVerdict(f"the test command exited {code}: {tail}")
		try:
			return readReport(reportPath)
		except RedError as error:  # a runner that never got to its tests can exit as one whose tests failed: its output says why
			raise NoVerdict(f"{error}; the test command exited {code}: {tail}") from error
	finally:
		shutil.rmtree(copyDir, ignore_errors=True)


def checkOf(cwd, base, files, cases, language, archiver=None):
	"""(Check, "") of the cases in the language's test command, or (None, reason) when it has none to run."""
	argv, profile = testArgvOf(language, toolPrograms())
	if argv is None:
		return None, textOf("driver_red_check_no_command_text").format(language=language)
	if shutil.which(argv[0]) is None:
		return None, textOf("driver_red_check_no_tool_text").format(tool=argv[0])
	files = [validFile(rel) for rel in files]
	if not files:
		raise RedError("no test file to copy")
	return Check(cwd, base, files, cases, argv, profile, archiver), ""


def scanRed(cwd, base, files, cases, language, runner=None, limitsFor=None, archiver=None):
	"""The red-check of the cases (pytest node ids) in the test files, against the base commit, as a RedResult.

	cwd: the topic worktree (the files are read from it). base: the base commit. files: the topic's test files (relative to cwd;
	one that is gone there is removed from the copy).
	cases: the node ids to judge (qa's new or changed cases; a reviewer's gap tests are left out by the caller).
	language: the profile name. runner, limitsFor, archiver: injected for tests (default: the test command run by
	runSandboxed, role_limits.gateLimits, archiveOf). Any exception is an error: the check never passes on a failure.
	"""
	cases = list(dict.fromkeys(cases))
	if not cases:
		return RedResult(SKIPPED, textOf("driver_red_check_no_cases_text"), ())
	try:
		check, reason = checkOf(cwd, base, files, cases, language, archiver)
		if check is None:
			return RedResult(SKIPPED, reason, ())
		results = resultsOf(check, runner, limitsFor)
		return resultFrom({case: verdictsOf(case, check.files, results) for case in cases})
	except Exception as error:  # fail closed: any failure here is an error, never a pass
		return RedResult(ERROR, f"{textOf('driver_red_check_error_prefix')}{type(error).__name__}: {error}", ())
