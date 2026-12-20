"""The red-check of the minor-fix graph: qa's new or changed test cases must fail on the unfixed code.

scanRed copies the base commit into a temporary directory (git archive of the base commit: the object store is read, no
worktree is added and the topic's repo is never written), copies qa's test files over it, and runs the language's test
command (home.json toolchains.languages.<lang>.test, without its fail-fast option) on the listed cases only. The run goes
under Landlock in a fresh gate directory with a private uv cache and TMPDIR; the copy lives in that directory and is removed on every path. The results come from
the JUnit report the run writes.

Verdict per case: a case that fails by an AssertionError is red, the wanted outcome. A case that passes on the base is a
block; its names go back to qa. A collection or import error, any other failure, an error or skip of the case, a missing
result, a command that cannot start, an exit code the profile does not name, or a copy or limits problem is an error: never
red and never pass. No test command, or no program for it on PATH, is a skip with the reason. No case is a skip with the
reason too. A reviewer's gap test is not in the list, so it is never required to be red.

Every value (command, drop and extra arguments, exit codes, texts) comes from config/home.json; nothing is hard-coded.
The language is a parameter: this module knows no language. The test command has no time limit: it ends when it ends, or
when the person stops the run.
"""

import io
import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
# nosemgrep: use-defused-xml — readReport rejects document types before this parser sees the JUnit data.
import xml.etree.ElementTree as ElementTree
from typing import NamedTuple

from driver import config, gate_limits, role_limits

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
	passing: tuple = ()  # the cases that pass on the base (a block); () otherwise


class RedError(Exception):
	"""A problem that makes the red-check an error (never red, never pass)."""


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


def validFile(rel, extensions):
	"""A test file path relative to the worktree: a plain relative path, no '..', with one of the profile's extensions."""
	path = pathlib.PurePosixPath(rel)
	if not rel or path.is_absolute() or ".." in path.parts or not any(rel.endswith(ext) for ext in extensions):
		raise RedError(f"{rel!r} is not a relative test file of the language (extensions {', '.join(extensions)})")
	return rel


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
	done = subprocess.run(["git", "-C", cwd, "archive", "--format=tar", base], capture_output=True, check=False)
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
	"""The copy: the base commit, then qa's test files over it (a file new on the topic is added, a changed one replaced)."""
	extractTar((archiver or archiveOf)(cwd, base), copyDir)
	for rel in files:
		source = os.path.join(cwd, rel)
		if os.path.islink(source) or not os.path.isfile(source):
			raise RedError(f"{rel} is not a regular test file in the worktree")
		target = os.path.join(copyDir, rel)
		os.makedirs(os.path.dirname(target), exist_ok=True)
		shutil.copyfile(source, target)


def runProcess(argv, cwd, preexec, env):
	"""(returncode, stdout, stderr) of one test command run under preexec with env (no time limit)."""
	done = gate_limits.runGateProcess(argv, cwd, preexec, env)
	return done.returncode, done.stdout, done.stderr


def commandFor(argv, reportPath, cases):
	"""The test command for the listed cases: the profile's command without its drop arguments (the fail-fast option would
	hide the cases behind the first failure), plus the configured extra arguments ({report} is the JUnit file) and the cases."""
	dropped = set(config.driverValue("driver_red_check_drop_args"))
	kept = [item for item in argv if item not in dropped]
	extra = [item.replace("{report}", reportPath) for item in config.driverValue("driver_red_check_extra_args")]
	return [*kept, *extra, *cases]


def invoke(argv, copyDir, limits, runner):
	try:
		return runner(argv, copyDir, limits.preexec, {**os.environ, **limits.env})
	except OSError as error:
		raise RedError(f"cannot run {argv[0]}: {error}") from error


def readReport(path):
	"""{(classname, name): (kind, type)}: kind is failure, error, skipped or passed; type is the child's type attribute."""
	try:
		with open(path, "rb") as report:
			data = report.read(MAX_JUNIT_REPORT_BYTES + 1)
		if len(data) > MAX_JUNIT_REPORT_BYTES:
			raise RedError(f"JUnit report at {path} exceeds {MAX_JUNIT_REPORT_BYTES} bytes")
		if b"<!DOCTYPE" in data.upper():
			raise RedError(f"JUnit report at {path} must not contain a document type")
		# nosemgrep: use-defused-xml-parse — DTDs are rejected above; JUnit needs only ordinary elements and attributes.
		tree = ElementTree.fromstring(data)
	except (OSError, ElementTree.ParseError) as error:
		raise RedError(f"no readable JUnit report at {path}: {error}") from error
	results = {}
	for case in tree.iter("testcase"):
		kind, typeName = PASSED, ""
		for child in case:
			if child.tag in ("failure", "error", "skipped"):
				kind, typeName = child.tag, child.get("type", "")
				break
		results[(case.get("classname", ""), case.get("name", ""))] = (kind, typeName)
	return results


def classify(case, files, results):
	"""(verdict, detail) of one case: RED, PASSED, or ERROR with the reason."""
	key = caseKey(case, files)
	if key not in results:
		return ERROR, "no result in the report"
	kind, typeName = results[key]
	if kind == PASSED:
		return PASSED, ""
	if kind == "failure" and typeName == textOf("driver_red_check_assertion_type"):
		return RED, ""
	return ERROR, f"{kind} {typeName}".strip()


def verdictOf(cases, files, results):
	errors, passing = [], []
	for case in cases:
		verdict, detail = classify(case, files, results)
		if verdict == ERROR:
			errors.append(f"{case}: {detail}")
		elif verdict == PASSED:
			passing.append(case)
	if errors:
		raise RedError("; ".join(errors))
	if passing:
		return RedResult(BLOCK, textOf("driver_red_check_block_text").format(cases=", ".join(passing)), tuple(passing))
	return RedResult(PASS, textOf("driver_red_check_pass_text").format(count=len(cases)), ())


def _check(cwd, base, files, cases, argv, profile, runner, limitsFor, archiver):
	for case in cases:
		caseKey(case, files)  # a case outside the copied files is refused before anything runs
	with role_limits.gateLimits(cwd, limitsFor) as limits:
		return runCopy(cwd, base, files, cases, argv, profile, runner, limits, archiver)


def runCopy(cwd, base, files, cases, argv, profile, runner, limits, archiver):
	copyDir = tempfile.mkdtemp(prefix=textOf("driver_red_check_copy_prefix"), dir=limits.env["TMPDIR"])
	try:
		materialize(cwd, base, copyDir, files, archiver)
		reportPath = os.path.join(copyDir, textOf("driver_red_check_report_file_name"))
		command = commandFor(argv, reportPath, cases)
		code, stdout, stderr = invoke(command, copyDir, limits, runner or runProcess)
		if code not in config.driverValue("driver_red_check_pass_exit_codes") and code not in profile.get("failed_exit_codes", []):
			tail = (stderr or stdout or "").strip()[-400:]
			raise RedError(f"the test command exited {code}: {tail}")
		results = readReport(reportPath)
		return verdictOf(cases, files, results)
	finally:
		shutil.rmtree(copyDir, ignore_errors=True)


def scanRed(cwd, base, files, cases, language, runner=None, limitsFor=None, archiver=None):
	"""The red-check of the cases (pytest node ids) in the test files, against the base commit, as a RedResult.

	cwd: the topic worktree (qa's files are read from it). base: the base commit. files: qa's test files (relative to cwd).
	cases: the node ids that must be red (qa's new or changed cases; a reviewer's gap tests are left out by the caller).
	language: the profile name. runner, limitsFor, archiver: injected for tests (default: the test command run by
	runProcess, role_limits.gateLimits, archiveOf). Any exception is an error: the check never passes on a failure.
	"""
	cases = list(dict.fromkeys(cases))
	if not cases:
		return RedResult(SKIPPED, textOf("driver_red_check_no_cases_text"), ())
	try:
		argv, profile = testArgvOf(language, toolPrograms())
		if argv is None:
			return RedResult(SKIPPED, textOf("driver_red_check_no_command_text").format(language=language), ())
		if shutil.which(argv[0]) is None:
			return RedResult(SKIPPED, textOf("driver_red_check_no_tool_text").format(tool=argv[0]), ())
		files = [validFile(rel, profile.get("extensions", [])) for rel in files]
		if not files:
			raise RedError("no test file to copy")
		return _check(cwd, base, files, cases, argv, profile, runner, limitsFor, archiver)
	except Exception as error:  # fail closed: any failure here is an error, never a pass
		return RedResult(ERROR, f"{textOf('driver_red_check_error_prefix')}{type(error).__name__}: {error}", ())
