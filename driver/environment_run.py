"""The run of the approved environment tests: both sides of every kind, in their sandbox, and the records of it.

Only the person's command starts it (minor_fix_run environment-test). takeRecords runs every kind the topic needs, for one
base and one HEAD:
1. What is needed is worked out again (environment_cases.requiredRuns) and must be what is approved. A topic that changes a
   test-runner file outside the protected paths, or a source of a built program the sandbox is given, is refused.
2. Each side is a copy made from git objects alone, never from the worktree: the candidate is HEAD's tree, the base side the
   base's tree with the approved files as HEAD has them. git archive is not used: an export-ignore would drop files. The built
   programs of the profile come from this home, the same for both sides; a tree with something of its own in their place is an error.
3. The sandbox must start and nest first (the profile's start_check), else the environment is not available.
4. The base side runs, its files go, then the candidate runs, also when the base side failed: one start shows both.
5. HEAD, the base, the worktree and the given programs are read again. Only when nothing moved are the records written, with the
   end of each side's output beside them.
A timeout, a stop, a crash or a missing environment writes nothing, so the run still waits for one. An exit code counts only when
bwrap reported that the command ran to its end (qg_common.BwrapStatus): a sandbox that did not start, or was killed, is no result.

The copies, the output and the report are in the suite's memory directory (hooks/lib/suite_tmp.py), in a directory of their own
with a lock: it is removed at the end, and one a killed driver left is removed by the next run. Nothing falls back to a disk.
The command runs in the cgroup scope of the gates when there is one, inside the test limits (gate_limits) and the kind's own
time limit. Its process group is recorded, so wt stop ends it.
"""

import contextlib
import datetime
import hashlib
import os
import resource
import subprocess
import time
from typing import NamedTuple

from driver import (adapter, config, environment_cases, environment_record, environment_sandbox, gate_limits, git, merge_git,
	project_test_command, red_check, run_control, tested_content, verification_modes)
from driver.environment_config import EnvironmentFault
from driver.environment_sandbox import Places, Unavailable

WHO = "environment-test"
VERDICTS = {red_check.RED: verification_modes.RED, red_check.PASSED: verification_modes.GREEN, red_check.ERROR: verification_modes.ERROR}
REMOVED = "0 " + "0" * 40
MEMINFO = "/proc/meminfo"


class Box(NamedTuple):
	"""One kind's sandbox on this machine: what every command of the run shares."""
	kind: object  # environment_config.Kind
	machine: object
	starter: list
	directory: str  # this run's directory in memory
	given: dict  # {name: environment_sandbox.Given} of the built programs


class Subject(NamedTuple):
	"""What the records are for."""
	cwd: str
	run: str
	topic: str
	base: str
	head: str


class Ended(NamedTuple):
	code: int
	seconds: float
	output: str  # the file


# ---- the records' place

def runDirOf(run):
	return os.path.join(os.path.expanduser(config.driverValue("driver_state_dir")), run)


def directoryOf(runDir):
	return os.path.join(runDir, config.driverValue("driver_environment_record_dir_name"))


def attemptPath(runDir):
	return os.path.join(directoryOf(runDir), config.driverValue("driver_environment_attempt_file_name"))


def readRecords(runDir, kinds):
	"""{kind: its record, None without one}. A file that can't be read as JSON is given as its text, which no check takes."""
	found = {}
	for kind in kinds:
		path = os.path.join(directoryOf(runDir), f"{kind}.json")
		try:
			found[kind] = run_control.readJson(path)
		except (OSError, ValueError) as error:
			found[kind] = f"unreadable: {error}"
	return found


# ---- the memory

def availableBytes():
	project_test_command.hookLibrary()  # puts the hook library on the path
	import memory_fit
	with open(MEMINFO, encoding="utf-8") as handle:
		return memory_fit.memAvailableKb(handle.read()) * 1024


@contextlib.contextmanager
def memoryDirectory():
	"""A fresh directory of this run in the suite's memory directory; the ones of ended runs go first."""
	qg = project_test_command.hookLibrary()
	import suite_tmp
	try:
		parent = suite_tmp.ownParent(suite_tmp.memoryDirectory(qg.homeconfig.load("hooks")[suite_tmp.DIR_KEY]))
		suite_tmp.sweep(parent, WHO)
		path, lock = qg.newRunDir(parent)
	except (suite_tmp.Refused, KeyError, OSError) as error:
		raise Unavailable(str(error)) from error
	try:
		yield path
	finally:
		qg.endRun(path)
		os.close(lock)


# ---- the copies

def writeCopy(cwd, tree, target, index, replaced=None):
	"""tree's files in the new directory target, by an index file of its own. replaced: {path: "mode blob" or ABSENT} put over it."""
	env = {"GIT_INDEX_FILE": index}
	git.git(cwd, *tested_content.GIT_OPTIONS, "read-tree", tree, env=env)
	entries = sorted((replaced or {}).items(), key=lambda item: item[1] != environment_cases.ABSENT)  # a removed file may make room
	if entries:
		text = "".join(f"{REMOVED if blob == environment_cases.ABSENT else blob}\t{path}\0" for path, blob in entries)
		git.git(cwd, *tested_content.GIT_OPTIONS, "update-index", "-z", "--index-info", stdin=text, env=env)
	os.mkdir(target)
	git.git(cwd, *tested_content.GIT_OPTIONS, "checkout-index", "--all", f"--prefix={target}/", env=env)
	os.remove(index)


# ---- one command in the sandbox

def limitFiles(maxBytes):
	"""The preexec that caps the size of one file, below the hard limit the process has."""
	setWithinHard = project_test_command.hookLibrary().setWithinHard
	return lambda: setWithinHard(resource.RLIMIT_FSIZE, maxBytes)


def runBounded(held, argv, preexec, output, timeoutSeconds):
	"""The exit code of one process in the scope held, in its own session, its output in the open file output. EnvironmentFault after
	timeoutSeconds. Whatever ends the wait, nothing of the process is left; its group is recorded for wt stop."""
	with adapter.registeringProcess() as hooks:
		# nosemgrep: dangerous-subprocess-use-audit — launches the sandbox line with argv and shell=False.
		process = subprocess.Popen(argv, cwd=os.path.dirname(output.name), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
			preexec_fn=preexec, start_new_session=True, pass_fds=held.passFds)
		adapter.registerProcess(process, hooks)
	leftovers = adapter.LeftoverWatch(process)
	try:
		held.started()
		code = process.wait(timeout=timeoutSeconds)
	except BaseException as primary:
		adapter.killProcessGroup(process)
		if isinstance(primary, subprocess.TimeoutExpired):
			raise EnvironmentFault(f"the run did not end within {timeoutSeconds} seconds and was stopped") from primary
		raise
	leftovers.finish()
	return code


def runCommand(box, name, source, command, timeoutSeconds):
	"""(Ended, the report file) of command in the sandbox, over the copy source."""
	report = reportFile(box, name)
	with contextlib.closing(project_test_command.hookLibrary().BwrapStatus()) as status:
		argv = environment_sandbox.argvOf(box.kind.settings, placesOf(box, source, report), box.machine, box.starter, command, status.writeFd)
		return runLine(argv, status, box, name, timeoutSeconds), report


def runLine(argv, status, box, name, timeoutSeconds):
	"""One sandbox line that reports to status, Ended. Unavailable when bwrap did not report the command's end: it never started,
	or was killed. EnvironmentFault when the run was ended from outside."""
	qg = project_test_command.hookLibrary()
	path = os.path.join(box.directory, f"{name}.log")
	started = time.monotonic()
	line = qg.SandboxLine(argv, argv, box.kind.settings, status)
	with qg.contained(qg.containment(), line, 1, WHO) as held, open(path, "xb") as output:
		# the filter's program writes the filter to a file in TMPDIR, gone as soon as it is open; /tmp could be a disk
		env = {**(held.env or {"PATH": os.environ.get("PATH", os.defpath)}), "TMPDIR": box.directory}
		clean = [config.driverValue("driver_red_check_env_program"), "-i", *(f"{key}={value}" for key, value in env.items())]
		try:
			code = runBounded(held, [*clean, *held.command], gate_limits.preexec(limitFiles(box.kind.settings["file_max_bytes"])),
				output, timeoutSeconds)
		except (OSError, subprocess.SubprocessError) as error:
			raise Unavailable(f"the sandbox can't be started: {error}") from error
		verdict = held.verdict()
	if verdict is not None:
		if verdict.kind == qg.cgroup_guard.NOT_STARTED:
			raise Unavailable(f"the sandbox did not start in its scope: {tailOf(path)}")
		if verdict.kind == qg.cgroup_guard.NO_RESULT:
			raise EnvironmentFault(f"the run gave no result: {verdict.reason}")
		code = verdict.code
	if not status.commandEnded():
		raise Unavailable(f"the sandbox did not start or was killed (exit {code}): {tailOf(path)}")
	return Ended(code, time.monotonic() - started, path)


def endOf(path, maxBytes):
	with open(path, "rb") as handle:
		handle.seek(max(0, os.path.getsize(path) - maxBytes))
		return handle.read(maxBytes)


def tailOf(path):
	return endOf(path, 400).decode("utf-8", "replace").strip()


# ---- one side

def reportFile(box, side):
	path = os.path.join(box.directory, f"{side}.xml")
	with open(path, "xb"):
		return path


def uvMount(program):
	"""Resolve the host executable before binding it into the sandbox."""
	qg = project_test_command.hookLibrary()
	try:
		return qg.toolPath("uv", program, WHO)
	except qg.homeconfig.ConfigError as error:
		raise Unavailable(str(error)) from error


def placesOf(box, source, report):
	tools = red_check.toolPrograms()
	return Places(source, report, uvMount(tools["uv"]), tools["wheels"], environment_sandbox.mountsOf(box.kind, box.given))


def checkStart(box, source):
	"""The profile's start check in the same sandbox: it must be able to nest."""
	settings = box.kind.settings
	ended, _ = runCommand(box, "start", source, settings["start_check"], config.driverValue("driver_environment_start_check_seconds"))
	if ended.code == environment_sandbox.COPY_FAILED:
		raise Unavailable(f"the copy does not fit into {settings['work_max_bytes']} bytes: {tailOf(ended.output)}")
	if ended.code != 0:
		raise Unavailable(f"the start check exited {ended.code}: {tailOf(ended.output)}")


def instancesOf(cases, results):
	"""Every result of a report as {"id", "verdict", "detail"}: under its case, or under its own name when it is of none."""
	found, known = [], set()
	for case in cases:
		for name, result in red_check.instancesOf(case, [case.split("::")[0]], results):
			verdict, detail = red_check.classify(result)
			found.append({"id": name, "verdict": VERDICTS[verdict], "detail": detail})
		classname, name = red_check.caseKey(case, [case.split("::")[0]])
		opener = name + config.driverValue("driver_red_check_parameter_open")
		known |= {key for key in results if key[0] == classname and (key[1] == name or key[1].startswith(opener))}
	return found + [{"id": f"{classname}::{name}", "verdict": verification_modes.ERROR, "detail": "no approved case"}
		for classname, name in results if (classname, name) not in known]


def runSide(box, side, source, cases):
	"""One side's record part, its output's file."""
	command = [*environment_sandbox.inside(box.kind.command), *red_check.reportArgs(environment_sandbox.REPORT), *cases]
	ended, report = runCommand(box, side, source, command, box.kind.timeoutSeconds)
	if ended.code == environment_sandbox.COPY_FAILED:
		raise Unavailable(f"the copy of the {side} side does not fit into /work: {tailOf(ended.output)}")
	if ended.code not in config.driverValue("driver_red_check_pass_exit_codes") + box.kind.failedExitCodes:
		raise EnvironmentFault(f"the test command of the {side} side exited {ended.code}: {tailOf(ended.output)}")
	try:
		results = red_check.readReport(report)
	except red_check.RedError as error:
		raise EnvironmentFault(f"the {side} side: {error}; the test command exited {ended.code}: {tailOf(ended.output)}") from error
	log = endOf(ended.output, config.driverValue("driver_environment_log_max_bytes"))
	return {"exit": ended.code, "seconds": round(ended.seconds, 1), "instances": instancesOf(cases, results),
		"log_sha256": hashlib.sha256(log).hexdigest()}, log


def emptyDirectory(directory):
	"""A side's files go before the next side's come: the need is one side's."""
	qg = project_test_command.hookLibrary()
	for name in os.listdir(directory):
		path = os.path.join(directory, name)
		if os.path.isdir(path):
			qg.removeTree(path)
		else:
			os.remove(path)


def runKind(cwd, box, run, base, head):
	"""({side key: record part}, {side: output}) of one kind."""
	parts, logs = {}, {}
	source, index = os.path.join(box.directory, "copy"), os.path.join(box.directory, "index")
	for side in run.sides:
		if side == verification_modes.BASE:
			writeCopy(cwd, base, source, index, run.files)
		else:
			writeCopy(cwd, head, source, index)
		environment_sandbox.checkFree(box.kind.programs, source, f"the {side} side")
		if not parts:
			checkStart(box, source)
		parts[environment_record.SIDE_NAMES[side]], logs[side] = runSide(box, side, source, run.cases)
		emptyDirectory(box.directory)
	return parts, logs


# ---- the whole run

def approvedNeeds(cwd, base, head, approvals):
	"""The Needs of HEAD, each required one approved as it is now; else an EnvironmentFault."""
	needs = environment_cases.requiredRuns(cwd, base, head)
	refusal = needs.refusal()
	if refusal:
		raise EnvironmentFault(refusal)
	for name, run in needs.required().items():
		problem = verification_modes.approvalProblem((approvals or {}).get(name), run.request())
		if problem:
			raise EnvironmentFault(f"kind {name}: {problem}")
	return needs


def checkUnchanged(kind, given):
	"""The programs are still the ones the run started with: a new build replaces the file, and the sides would differ."""
	now = environment_sandbox.givenOf(kind)
	other = [name for name in given if now[name] != given[name]]
	if other:
		raise EnvironmentFault(f"{', '.join(other)} changed during the run: nothing is recorded")


def movedSince(cwd, base, head):
	"""What is no longer as it was when the run started, "" when nothing moved."""
	if git.git(cwd, "rev-parse", "HEAD").strip() != head:
		return "HEAD"
	if git.baseCommit(cwd) != base:
		return "the base"
	return "the worktree" if merge_git.leftoversOf(cwd) else ""


def utcNow():
	return datetime.datetime.now(datetime.timezone.utc)


def takeRecords(subject, runDir, approvals, now=utcNow):
	"""Runs what the topic needs and writes the records (module doc). {kind: record}; an EnvironmentFault writes nothing."""
	cwd, run, topic, base, head = subject
	needs = approvedNeeds(cwd, base, head, approvals)
	records, logs = {}, {}
	try:
		for name, required in needs.tested().items():
			kind = needs.kinds[name]
			starter, machine = environment_sandbox.starterOf(kind.settings), environment_sandbox.machineOf(kind.settings)
			given = environment_sandbox.givenOf(kind)
			with memoryDirectory() as directory:
				import suite_tmp
				environment_sandbox.checkMemory(kind.settings, availableBytes(), suite_tmp.freeBytes(directory), directory)
				parts, logs[name] = runKind(cwd, Box(kind, machine, starter, directory, given), required, base, head)
			checkUnchanged(kind, given)
			records[name] = environment_record.recordOf(required.request(), approvals[name], parts, run=run, topic=topic, base=base,
				head=head, isolation=environment_sandbox.isolationOf(kind, machine, starter), finished_at=now().isoformat(),
				programs=[{"name": program, "sha256": found.sha256} for program, found in given.items()])
		moved = movedSince(cwd, base, head)
	except (git.GitError, OSError, merge_git.Failed, red_check.RedError) as error:
		raise EnvironmentFault(f"the run failed: {error}") from error
	if moved:
		raise EnvironmentFault(f"{moved} changed during the run: nothing is recorded")
	directory = directoryOf(runDir)
	os.makedirs(directory, exist_ok=True)
	for name, record in records.items():
		for side, log in logs[name].items():
			with open(os.path.join(directory, f"{name}.{side}.log"), "wb") as handle:
				handle.write(log)
		run_control.writeJson(os.path.join(directory, f"{name}.json"), record)
	return records
