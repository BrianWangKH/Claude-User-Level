"""Executor adapter: a CLI adapter builds the argv of one role and turns its raw output into a RoleResult.

The graph and the role nodes never see CLI output: they get RoleResult only. RoleRunner joins a CLI adapter with
an executor (runs the process) and a filesystem restriction (injected; tests pass None). Another CLI plugs in as one
more class with argv() and normalize(); the graph does not change.

The Claude CLI runs with --output-format stream-json: one JSON object per line. The executor hands each line to
onLine as it arrives (the progress record, ProgressRecorder); normalize reads the last result line. For a role with a
report JSON Schema the header is the result line's structured_output (checked against the schema), otherwise the
header is parsed from the result text. The adapter reads system, assistant, rate-limit and result events.
"""

import contextlib
import hashlib
import io
import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Protocol

from driver import config, git, report_json_schema, role_limits

# Protocol words the graph routes on (the report schema of hooks/lib/report-schema.json).
STATUS_DONE = "DONE"
VERDICT_APPROVE = "APPROVE"
VERDICT_CHANGES_REQUESTED = "CHANGES REQUESTED"

PROCESS_STARTED_HOOKS = []  # callables(pid): run after each role process starts (minor_fix_run records its process group)

HEADER_LINE = re.compile(r"^([A-Z][A-Z-]*):\s*(.*)$")
BODY_KEY = "BODY"  # the header key that holds a body role's whole result text (driver_report_body_roles)

# stream-json lines the progress record keeps: an assistant message (its tool calls and usage) and the result. Every
# other line type (system: hook lines, init, thinking tokens; rate_limit_event; user: tool results with their bodies)
# is dropped before anything is read from it.
RECORDED_TYPES = ("assistant", "result")


@dataclass(frozen=True)
class Completed:
	"""What the executor saw: returncode is None when the process never ran or timed out. stdout is every line the
	process printed, in order."""

	returncode: object
	stdout: str
	stderr: str


@dataclass(frozen=True)
class RoleResult:
	"""A role's outcome, normalized by the adapter: ok, the report header (empty when none), a message when not ok, and
	the CLI session id of the run (empty when the CLI gave none), which a later run of the role may continue."""

	ok: bool
	header: dict = field(default_factory=dict)
	message: str = ""
	sessionId: str = ""
	retryFresh: bool = True


class CliAdapter(Protocol):
	"""What a CLI must provide: the argv of one role (resumeSession: the session to continue, "" for a fresh run;
	addDir: the directory the role may use besides the worktree, "" for none; appendSystemPromptFile: the rules file of
	the role's skills, "" for none), and the normalization of its output."""

	def argv(self, role: str, promptMd: str, budgetUsd: float, resumeSession: str = "", addDir: str = "",
			appendSystemPromptFile: str = "", roleSettings: dict | None = None, upgraded: bool = False) -> list: ...

	def normalize(self, role: str, returncode, stdout: str, stderr: str) -> RoleResult: ...


def parseHeader(text):
	"""The report header: one KEY: value (or KEY:value) per line, after any leading blank lines, up to the first
	line that isn't one."""
	header = {}
	started = False
	for line in text.splitlines():
		if not started and not line.strip():
			continue
		match = HEADER_LINE.match(line)
		if not match:
			break
		started = True
		header[match.group(1)] = match.group(2).strip()
	return header


def resultEvent(stdout):
	"""The last result line of a stream-json output, or None when there is none. Lines that are not JSON objects are
	skipped."""
	found = None
	for line in stdout.splitlines():
		try:
			event = json.loads(line)
		except ValueError:
			continue
		if isinstance(event, dict) and event.get("type") == "result":
			found = event
	return found


def failureDetail(stdout, stderr):
	"""Why a claude process failed: its stderr and the text of its result line (an API error is only there), cut at
	driver_role_error_max_chars."""
	text = (resultEvent(stdout) or {}).get("result")
	parts = [part.strip() for part in (stderr, text) if isinstance(part, str) and part.strip()]
	detail = "; ".join(parts) or "no reason given"
	limit = config.driverValue("driver_role_error_max_chars")
	return detail if len(detail) <= limit else detail[:limit] + "..."


class ProcessCleanupError(RuntimeError):
	"""Cleanup could not verify or stop every process in a gate's session."""


def killProcessGroup(process):
	"""Kills the process group of a process started with start_new_session (its pid is the group id) and reaps the
	leader. Gate tools may start processes in their own process groups, so cancellation kills every live process still
	in the gate's exclusive session. pidfds bind each signal to the process inspected, avoiding a stale PID/group kill."""
	errors = []
	try:
		killSessionProcesses(process.pid)
	except ProcessCleanupError as error:
		errors.append(str(error))
	try:
		os.killpg(process.pid, signal.SIGKILL)
	except ProcessLookupError:
		pass  # the group is already gone
	except OSError as error:
		errors.append(f"cannot kill process group {process.pid}: {error}")
	try:
		process.wait()
	except (OSError, subprocess.SubprocessError) as error:
		errors.append(f"cannot reap process {process.pid}: {error}")
	try:
		killSessionProcesses(process.pid)  # catch a child forked during the first scan, including after leader exit
	except ProcessCleanupError as error:
		errors.append(str(error))
	for pipe in (process.stdout, process.stderr):
		if pipe is not None:
			try:
				pipe.close()
			except OSError as error:
				errors.append(f"cannot close process pipe: {error}")
	if errors:
		raise ProcessCleanupError("; ".join(errors))


def killSessionProcesses(sessionId):
	"""Kills non-leader processes in sessionId, including reparented children, through identity-bound pidfds; how many
	live ones it found."""
	found = 0
	try:
		entries = os.listdir("/proc")
	except OSError as error:
		raise ProcessCleanupError(f"cannot inspect /proc while cleaning session {sessionId}: {error}") from error
	if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
		raise ProcessCleanupError("pidfd cleanup is unsupported: os.pidfd_open or signal.pidfd_send_signal is unavailable")
	errors = []
	for entry in entries:
		if not entry.isdigit():
			continue
		pid = int(entry)
		if pid == sessionId:
			continue  # kill the session leader's group after its members
		try:
			pidfd = os.pidfd_open(pid)
		except ProcessLookupError:
			continue  # exited after /proc was listed
		except OSError as error:
			errors.append(f"cannot open pidfd for process {pid}: {error}")
			continue
		try:
			with open(f"/proc/{pid}/stat", encoding="ascii") as stream:
				fields = stream.read().rsplit(")", 1)[1].split()
			# After comm: state, ppid, pgrp, session. The pidfd keeps this identity stable after inspection.
			if int(fields[3]) == sessionId and fields[0] != "Z":
				found += 1
				try:
					signal.pidfd_send_signal(pidfd, signal.SIGKILL)
				except ProcessLookupError:
					pass  # exited after inspection
				except OSError as error:
					errors.append(f"cannot signal session process {pid}: {error}")
		except (FileNotFoundError, ProcessLookupError):
			pass  # exited after pidfd_open
		except (OSError, ValueError, IndexError) as error:
			errors.append(f"cannot inspect session process {pid}: {error}")
		finally:
			try:
				os.close(pidfd)
			except OSError as error:
				errors.append(f"cannot close pidfd for process {pid}: {error}")
	if errors:
		raise ProcessCleanupError("; ".join(errors))
	return found


def endSession(sessionId):
	"""Kills what is left of a session whose leader has ended, scanning again until a scan finds nothing alive (a leftover
	may fork while it is scanned). ProcessCleanupError when something is still alive after driver_stop_grace_seconds."""
	deadline = time.monotonic() + config.driverValue("driver_stop_grace_seconds")
	while killSessionProcesses(sessionId):
		if time.monotonic() >= deadline:
			raise ProcessCleanupError(f"processes of session {sessionId} are still running after they were killed")
		time.sleep(config.driverValue("driver_stop_poll_seconds"))


class LeftoverWatch:
	"""Ends what a process (started with start_new_session) leaves running when it exits by itself. A thread waits for the
	leader's exit without reaping it, so a leftover that holds the output pipe cannot keep the driver waiting for the end of
	the output; finish(), called once the leader is reaped, returns only when nothing of the session is left. A process that
	made its own session (setsid) is outside: only a pid namespace (the gate sandbox) reaches it."""

	def __init__(self, process):
		self.pid = process.pid
		self.thread = threading.Thread(target=self.watch, daemon=True)
		self.thread.start()

	def watch(self):
		try:
			os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
			endSession(self.pid)
		except (ChildProcessError, ProcessCleanupError):
			pass  # reaped already, or a scan that failed: finish() scans again and raises

	def finish(self):
		self.thread.join()
		endSession(self.pid)


def roleEnvironment(own=None):
	"""The whole environment of a Claude role process: of the driver's own variables only the names in
	driver_role_env_names, then own (what the driver sets for this role). The key variable of every configured provider
	(driver_runtime_profiles providers, auth.env) is left out even when a list names it: it is the driver's alone."""
	allowed = {name: os.environ[name] for name in config.driverValue("driver_role_env_names") if name in os.environ}
	providers = config.runtimeValue("driver_runtime_profiles").get("providers", {})
	keys = {provider["auth"].get("env") for provider in providers.values()}
	return {name: value for name, value in {**allowed, **(own or {})}.items() if name not in keys}


def textOf(stream):
	"""A role's output pipe as text, line by line. Bytes that are not UTF-8 are read with replacement characters: a strict
	reader stops at the first one, and the lines after it, the result among them, would be lost without a word."""
	return io.TextIOWrapper(stream, encoding="utf-8", errors="replace")


def pumpLines(stream, out):
	"""Puts each line of stream on out as it arrives, then None at the end of the stream (also when the kill closed it)."""
	try:
		for line in stream:
			out.put(line)
	except (OSError, ValueError):
		pass  # the pipe was closed by the kill: the end is reported below
	finally:
		out.put(None)
		stream.close()


def readStderr(stream, out):
	"""Reads all of stream into out[0] (empty when the kill closed the pipe first)."""
	try:
		out.append(stream.read())
	except (OSError, ValueError):
		pass
	finally:
		stream.close()


@contextlib.contextmanager
def registeringProcess():
	"""Coordinate process creation with stop, including in parallel gate branches."""
	hooks = tuple(PROCESS_STARTED_HOOKS)
	with contextlib.ExitStack() as stack:
		for hook in hooks:
			if hasattr(hook, "starting"):
				stack.enter_context(hook.starting())
		yield hooks


def registerProcess(process, hooks):
	try:
		for hook in hooks:
			hook(process.pid)
	except BaseException:
		killProcessGroup(process)
		raise


def runProcessDefault(argv, cwd, timeoutSeconds, preexec=None, env=None, onLine=None):
	"""Runs argv in its own session (a process group) with the environment of a role (roleEnvironment: the allowlist, and env
	when given). A failing preexec (the Landlock limit) is a process that never ran: Completed with no returncode, never a
	run without the limit.
	stdout is read line by line as the process writes it: each line goes to onLine (when given) as it arrives, and
	Completed.stdout holds all of them (textOf). At timeoutSeconds of wall-clock time the whole group is killed and the result is
	Completed with no returncode and no output: a timed-out role never yields a partial result. Any other exit of the
	wait (an interrupt) kills the group too, and what a role that ended by itself left running is killed (LeftoverWatch)."""
	fullEnv = roleEnvironment(env)
	try:
		with registeringProcess() as hooks:
			# nosemgrep: dangerous-subprocess-use-audit — launches the configured Claude CLI with argv and shell=False.
			process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
				stderr=subprocess.PIPE, preexec_fn=preexec, env=fullEnv, start_new_session=True)
			registerProcess(process, hooks)
	except (OSError, subprocess.SubprocessError) as error:
		return Completed(None, "", f"cannot start {argv[0]}: {error}")
	leftovers = LeftoverWatch(process)
	lines = queue.Queue()
	errors = []
	threading.Thread(target=pumpLines, args=(textOf(process.stdout), lines), daemon=True).start()
	errReader = threading.Thread(target=readStderr, args=(textOf(process.stderr), errors), daemon=True)
	errReader.start()
	deadline = time.monotonic() + timeoutSeconds
	collected = []
	timedOut = Completed(None, "", f"timed out after {timeoutSeconds} seconds")
	try:
		while True:
			try:
				line = lines.get(timeout=max(deadline - time.monotonic(), 0))
			except queue.Empty:
				killProcessGroup(process)
				return timedOut
			if line is None:
				break
			collected.append(line)
			if onLine is not None:
				onLine(line)
		process.wait(timeout=max(deadline - time.monotonic(), 0))
	except subprocess.TimeoutExpired:
		killProcessGroup(process)
		return timedOut
	except BaseException as primary:
		try:
			killProcessGroup(process)
		except ProcessCleanupError as cleanup:
			raise primary from cleanup
		raise
	leftovers.finish()
	errReader.join(timeout=max(deadline - time.monotonic(), 0))
	return Completed(process.returncode, "".join(collected), errors[0] if errors else "")


def runGateProcess(argv, cwd, preexec=None, env=None, passFds=(), onStarted=None):
	"""Runs one gate program in cwd, in its own session (a process group), with no time limit: it returns when the process
	ends. env (when given) is added to the inherited environment; a failing preexec (the Landlock limit) raises, as a start
	failure does (OSError). Output that is not UTF-8 is read with replacement characters: a gate's bytes never raise here,
	since the callers know only start failures. The group is recorded through PROCESS_STARTED_HOOKS, so a stop of the run
	reaches it. An interrupt while waiting kills the group and is raised again; what a gate that ended by itself left running
	is killed (LeftoverWatch). passFds: descriptors the process keeps; onStarted() is called once it runs (a contained run
	closes its own end of the report pipe there, qg_common.contained)."""
	fullEnv = None if env is None else {**os.environ, **env}
	with registeringProcess() as hooks:
		# nosemgrep: dangerous-subprocess-use-audit — launches the configured gate executable with argv and shell=False.
		process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
			preexec_fn=preexec, env=fullEnv, start_new_session=True, pass_fds=passFds)
		registerProcess(process, hooks)
	leftovers = LeftoverWatch(process)
	try:
		if onStarted is not None:
			onStarted()
		stdout, stderr = process.communicate()
	except BaseException as primary:
		try:
			killProcessGroup(process)
		except ProcessCleanupError as cleanup:
			raise primary from cleanup
		raise
	leftovers.finish()
	return Completed(process.returncode, outputText(stdout), outputText(stderr))


def outputText(data):
	"""A gate's output as text, with the line ends a text pipe would give ("\\r\\n" and "\\r" are "\\n")."""
	return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def shortText(value, limit):
	"""The value as text, cut to limit characters (ends with three dots when cut)."""
	text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
	return text if len(text) <= limit else text[:limit] + "..."


class ProgressRecorder:
	"""The progress record of one role run: JSON records written to sink (an object with write(record)), one per tool
	call, one per assistant message's usage (counted once per message id) and one for the result (final cost). Lines
	are filtered first (RECORDED_TYPES); the tool results, thinking and hook lines are never read into a record.

	feed(line) never raises: a recording failure leaves the role's result as it is.
	"""

	def __init__(self, role, sink, inputMaxChars, now=time.time):
		self.role = role
		self.sink = sink
		self.inputMaxChars = inputMaxChars
		self.now = now
		self.seenMessages = set()
		self.seenTools = set()

	def begin(self, resumeSession, *, effort=None, override=False, runtime="claude"):
		"""The record that opens one role process (its resume id, "" for a fresh run): run_cost.py cuts the progress file
		into processes with it. A recording failure is dropped, as in feed."""
		try:
			self.emit({"event": config.driverValue("driver_progress_session_start_event"), "resume": resumeSession or "",
				"effort": effort, "repair_override": override, "runtime": runtime})
		except Exception:  # noqa: BLE001 - a recording failure never changes the role's result
			pass

	def feed(self, line):
		try:
			self.record(line)
		except Exception:  # noqa: BLE001 - a recording failure never changes the role's result
			pass

	def record(self, line):
		try:
			event = json.loads(line)
		except ValueError:
			return
		if not isinstance(event, dict) or event.get("type") not in RECORDED_TYPES:
			return
		if event["type"] == "assistant":
			self.recordAssistant(event.get("message") or {})
		else:
			self.emit({
				"event": "result",
				"is_error": bool(event.get("is_error")),
				"total_cost_usd": event.get("total_cost_usd"),
				"session_id": event.get("session_id"),
				"usage": event.get("usage") if isinstance(event.get("usage"), dict) else {},
			})

	def recordAssistant(self, message):
		messageId = message.get("id")
		usage = message.get("usage")
		if messageId and messageId not in self.seenMessages and isinstance(usage, dict):
			self.seenMessages.add(messageId)  # one line per content block repeats the message and its usage
			self.emit({"event": "usage", "message_id": messageId, "model": message.get("model"), "usage": usage})
		for block in message.get("content") or []:
			if isinstance(block, dict) and block.get("type") == "tool_use":
				self.recordToolUse(block)

	def recordToolUse(self, block):
		toolId = block.get("id")
		if toolId:
			if toolId in self.seenTools:
				return
			self.seenTools.add(toolId)
		tool = block.get("input")
		tool = tool if isinstance(tool, dict) else {}
		self.emit({
			"event": "tool_call",
			"name": str(block.get("name", "")),
			"input": {str(key): shortText(value, self.inputMaxChars) for key, value in tool.items()},
		})

	def emit(self, record):
		self.sink.write({"role": self.role, "ts": self.now(), **record})


class JsonLinesSink:
	"""Appends each record as one JSON line to path (the directory is made when missing)."""

	def __init__(self, path):
		self.path = path

	def write(self, record):
		os.makedirs(os.path.dirname(self.path), exist_ok=True)
		with open(self.path, "a", encoding="utf-8") as handle:
			handle.write(json.dumps(record, sort_keys=True) + "\n")


def progressPath(cwd):
	"""<common git dir>/<driver_progress_dir_name>/<sha256 of the worktree's resolved path>.jsonl: outside the worktree,
	and under the common git dir, which the role process may only read (role_limits.py). A hash of the path, not the
	name: two worktrees may share a basename."""
	_, commonDir = git.gitDirs(cwd)
	return progressPathIn(commonDir, cwd)


def progressPathIn(commonDir, cwd):
	"""progressPath with the common git dir given: a worktree that does not exist yet has no git dir to ask, and the run's node
	events are written before it is created."""
	digest = hashlib.sha256(os.path.realpath(cwd).encode("utf-8")).hexdigest()
	return os.path.join(commonDir, config.driverValue("driver_progress_dir_name"), f"{digest}.jsonl")


def progressSinkFor(cwd):
	return JsonLinesSink(progressPath(cwd))


def reportBody(header, text):
	"""The CLI may return the tool JSON itself as result. Route only validated decisions."""
	body = header.get(BODY_KEY, text)
	if "DECISION" not in header or not isinstance(header["DECISION"], list):
		return body
	lines = [f"DECISION: {decision}" for decision in header["DECISION"]]
	notes = [line for line in body.splitlines() if not line.strip().startswith("DECISION:")]
	return "\n".join(lines + notes) + "\n"


class ClaudeCliAdapter:
	def __init__(self, command=None, permissionMode=None, outputFormat=None, extraArgs=None, jsonSchemaFlag=None,
			schemaFile=None, resumeFlag=None, headlessFlags=None, verboseFlag=None, addDirFlag=None,
			appendSystemPromptFlag=None, settingsFlag=None, settings=None):
		self.command = command if command is not None else config.driverValue("driver_claude_command")
		self.jsonSchemaFlag = (jsonSchemaFlag if jsonSchemaFlag is not None
			else config.driverValue("driver_json_schema_flag"))  # "" = no schema is passed
		self.resumeFlag = (resumeFlag if resumeFlag is not None
			else config.driverValue("driver_resume_flag"))  # "" = no run continues a session
		self.schemaFile = schemaFile  # None = the configured report-schema.json (report_json_schema.defaultSchemaPath)
		self.permissionMode = (permissionMode if permissionMode is not None
			else config.driverValue("driver_claude_permission_mode"))
		self.outputFormat = (outputFormat if outputFormat is not None
			else config.driverValue("driver_claude_output_format"))
		self.verboseFlag = (verboseFlag if verboseFlag is not None
			else config.driverValue("driver_claude_verbose_flag"))  # "" = no verbose argument
		self.addDirFlag = (addDirFlag if addDirFlag is not None
			else config.driverValue("driver_add_dir_flag"))  # "" = the temp directory is not added
		self.appendSystemPromptFlag = (appendSystemPromptFlag if appendSystemPromptFlag is not None
			else config.driverValue("driver_append_system_prompt_flag"))  # "" = no rules file can be passed
		self.settingsFlag = (settingsFlag if settingsFlag is not None
			else config.driverValue("driver_claude_settings_flag"))  # "" = no settings flag
		self.settings = (settings if settings is not None
			else config.driverValue("driver_claude_settings"))  # "" = no settings are passed (home.json)
		self.headlessFlags = list(headlessFlags if headlessFlags is not None
			else config.headlessClaudeFlags())  # home.json hooks.headless_claude_flags
		self.extraArgs = list(extraArgs if extraArgs is not None else config.driverValue("driver_claude_extra_args"))

	def argv(self, role, promptMd, budgetUsd, resumeSession="", addDir="", appendSystemPromptFile="", roleSettings=None,
			upgraded=False):
		"""A repair overrides only the model. Effort and tools stay with the agent."""
		scoped = roleSettings is not None and role in config.driverValue("driver_write_subdirs_by_role")
		return [
			self.command, "-p", promptMd, "--agent", role,
			"--permission-mode", "dontAsk" if scoped else self.permissionMode, "--max-budget-usd", str(budgetUsd),
			"--output-format", self.outputFormat, *self.verboseArgs(), *self.headlessFlags, *self.settingsArgs(roleSettings),
			*self.addDirArgs(addDir), *self.appendPromptArgs(appendSystemPromptFile), *self.schemaArgs(role),
			*self.resumeArgs(resumeSession), *self.extraArgs, *repairModelArgs(upgraded),
		]

	def verboseArgs(self):
		return [self.verboseFlag] if self.verboseFlag else []

	def settingsArgs(self, roleSettings=None):
		"""[flag, the settings JSON] when both are configured; [] otherwise. The role settings apply only to the spawned process."""
		if roleSettings is not None:
			if not self.settingsFlag:
				raise config.ConfigError("Claude native role restrictions require --settings")
			return [self.settingsFlag, json.dumps(roleSettings)]
		return [self.settingsFlag, self.settings] if self.settingsFlag and self.settings else []

	def addDirArgs(self, addDir):
		"""[flag, the directory] when a directory is given and a flag is configured; [] otherwise."""
		return [self.addDirFlag, addDir] if addDir and self.addDirFlag else []

	def appendPromptArgs(self, promptFile):
		"""[flag, the rules file] when a file is given; [] otherwise. A file with no flag configured is a config error, never
		a run without the rules."""
		if not promptFile:
			return []
		if not self.appendSystemPromptFlag:
			raise config.ConfigError("driver_append_system_prompt_flag is empty: a role's rules file cannot be passed")
		return [self.appendSystemPromptFlag, promptFile]

	def resumeArgs(self, resumeSession):
		"""[resume flag, the session id] when a session is to be continued and a flag is configured; [] otherwise (a fresh
		run). The id is not checked here: the CLI refuses an unknown one, and the node then runs the role fresh."""
		if not resumeSession or not self.resumeFlag:
			return []
		return [self.resumeFlag, resumeSession]

	def headerSchema(self, role):
		"""The role's report JSON Schema when the adapter passes one (a schema flag is configured and the role has a schema),
		else None. A schema file that cannot be read raises (a config error), never a run without the schema."""
		if not self.jsonSchemaFlag:
			return None
		return report_json_schema.schemaFor(role, self.schemaFile)

	def schemaArgs(self, role):
		"""[flag, the role's JSON Schema as a string, in the form the API takes (toolSchema)] when headerSchema gives one; []
		otherwise."""
		schema = self.headerSchema(role)
		if schema is None:
			return []
		return [self.jsonSchemaFlag, json.dumps(report_json_schema.toolSchema(schema), sort_keys=True)]

	def normalize(self, role, returncode, stdout, stderr):
		if returncode is None:
			return RoleResult(ok=False, message=stderr)
		if returncode != 0:
			return RoleResult(ok=False, message=f"exit {returncode}: {failureDetail(stdout, stderr)}")
		result = resultEvent(stdout)
		if result is None:
			return RoleResult(ok=False, message=f"{role}: output has no result line")
		if "result" not in result:
			return RoleResult(ok=False, message=f"{role}: output has no result")
		if result.get("is_error"):
			return RoleResult(ok=False, message=f"{role}: error result: {failureDetail(stdout, stderr)}")
		return self.roleReport(role, result)

	def roleReport(self, role, result):
		text = str(result["result"])
		schema = self.headerSchema(role)
		if schema is None:
			header = parseHeader(text)
		else:
			structured = result.get("structured_output")
			reason = report_json_schema.violation(schema, structured)
			if reason:
				return RoleResult(ok=False, message=f"{role}: invalid structured output: {reason}")
			header = dict(structured)
		if role in config.driverValue("driver_report_body_roles") or header.get("STATUS") == "BLOCKED":
			header[BODY_KEY] = reportBody(header, text)
		sessionId = result.get("session_id")  # a missing or non-string id is ""
		return RoleResult(ok=True, header=header, sessionId=sessionId if isinstance(sessionId, str) else "")


class RolePromptError(Exception):
	"""A role's rules cannot be read: its agent file, its frontmatter, or a listed skill that no skills directory has."""


def findIn(cwd, dirsKey, relPath):
	"""The first existing file <dir>/<relPath> of the directories driverValue(dirsKey) names, in order (a relative one is
	under cwd, ~ is expanded), or None."""
	for base in config.driverValue(dirsKey):
		directory = os.path.join(cwd, os.path.expanduser(base))
		path = os.path.join(directory, relPath)
		if os.path.isfile(path):
			root = os.path.realpath(directory)
			if not os.path.isabs(os.path.expanduser(base)) and not root.startswith(os.path.realpath(cwd) + os.sep):
				raise RolePromptError("role instruction directory escapes the worktree")
			if not os.path.realpath(path).startswith(root + os.sep):
				raise RolePromptError("role instruction file escapes its configured directory")
			return path
	return None


def agentPath(role, cwd):
	"""The role's agent file <role><driver_agent_file_suffix>, looked up in driver_agent_dirs (project first)."""
	path = findIn(cwd, "driver_agent_dirs", role + config.driverValue("driver_agent_file_suffix"))
	if path is None:
		raise RolePromptError(f"no agent file for {role} in the project's or the user's agents directory")
	return path


def agentEffort(role, cwd):
	"""Record only a declared effort level. Missing metadata must not affect a launch."""
	try:
		with open(agentPath(role, cwd), encoding="utf-8") as handle:
			if next(handle, "").strip() != "---":
				return None
			for line in handle:
				if line.strip() == "---":
					break
				if line.startswith("effort:"):
					value = line.partition(":")[2].strip()
					return value if value in ("low", "medium", "high", "xhigh", "max") else None
	except (OSError, UnicodeError, RolePromptError):
		return None
	return None


def frontmatterSkills(text, path):
	"""The skill names of an agent file's frontmatter block list (driver_agent_skills_key), in order; [] when the file has no
	frontmatter. A skills value in another form (an inline list, an unclosed block) is an error: never read as no skills."""
	fence = config.driverValue("driver_frontmatter_fence")
	key = config.driverValue("driver_agent_skills_key") + ":"
	lines = text.splitlines()
	if not lines or lines[0].strip() != fence:
		return []
	names, inSkills = [], False
	for line in lines[1:]:
		stripped = line.strip()
		if stripped == fence:
			return list(dict.fromkeys(names))
		if not stripped:
			continue
		if inSkills and stripped.startswith("- "):
			names.append(stripped[2:].strip())
			continue
		if line[0].isspace():
			continue
		inSkills = stripped == key
		if line.startswith(key) and not inSkills:
			raise RolePromptError(f"{path}: {key} must be a block list, one '- name' line per skill")
	raise RolePromptError(f"{path}: the frontmatter is not closed by a {fence} line")


def skillText(name, cwd):
	"""(path, text) of a listed skill: <dir>/<name>/SKILL.md in driver_skill_dirs (the project's first). None for an optional
	note skill (name ends with driver_optional_skill_suffix) that no directory has; any other missing skill is an error."""
	fileName = config.driverValue("driver_skill_file_name")
	path = findIn(cwd, "driver_skill_dirs", os.path.join(name, fileName))
	if path is None:
		suffix = config.driverValue("driver_optional_skill_suffix")
		if suffix and name.endswith(suffix):
			return None
		raise RolePromptError(f"skill {name} is listed by the agent but not found in the project's or the user's skills directory")
	with open(path, encoding="utf-8") as handle:
		return path, handle.read()


def rolePromptFile(role, cwd, tmpDir):
	"""Writes the SKILL.md texts of the skills the role's agent lists into tmpDir (the role's own temp directory), in list
	order, each under its header line, and returns the file's path. "" when no skill applies (no file, no flag). Any
	unreadable agent, frontmatter or required skill raises: RoleRunner makes the role not ok, never a run without its rules."""
	if not tmpDir:
		raise RolePromptError("no temp directory to write the role's rules file into")
	path = agentPath(role, cwd)
	with open(path, encoding="utf-8") as handle:
		names = frontmatterSkills(handle.read(), path)
	sections = []
	for name in names:
		found = skillText(name, cwd)
		if found is None:
			continue
		skillPath, text = found
		header = config.driverValue("driver_role_prompt_section").format(name=name, path=skillPath)
		sections.append(f"{header}\n{text.rstrip()}\n")
	if not sections:
		return ""
	out = os.path.join(tmpDir, config.driverValue("driver_role_prompt_file_name").format(role=role))
	# The previous role could have left a link at the output name. Replace the entry without following it.
	with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=tmpDir, delete=False) as handle:
		handle.write("\n".join(sections))
	os.replace(handle.name, out)
	return out


def repairModelArgs(upgraded):
	"""The model flag of a role sent back for repair; an empty config value keeps the agent's own model."""
	model = config.runtimeValue("driver_repair_model") if upgraded else ""
	if not isinstance(model, str):
		raise config.ConfigError("driver_repair_model must be a string")
	return ["--model", model] if model else []


def roleOptions(limits, resumeSession, upgraded):
	argvExtra = {"upgraded": True} if upgraded else {}
	if resumeSession:
		argvExtra["resumeSession"] = resumeSession
	if limits.env is not None and "TMPDIR" in limits.env:
		argvExtra["addDir"] = limits.env["TMPDIR"]  # the topic's own temp directory is the one directory added
	if limits.settings is not None:
		argvExtra["roleSettings"] = limits.settings
	return argvExtra


class RoleRunner:
	"""Runs one role: argv from the CLI adapter, the process from the executor, the limits from restrict(cwd).

	restrict(cwd) returns a RoleLimits with a Landlock preexec or native CLI settings and the topic
	environment in production, or None (tests: no limit, the inherited environment). A restriction that cannot be made
	makes the role not ok, with its reason in the message: a role never runs unrestricted. The topic's temp directory
	(the TMPDIR) is the directory the role may add (--add-dir).

	progressFor(cwd) returns the sink of the role's progress record (production: progressSinkFor), or None for no record
	(the default; tests). A sink that cannot be made records nothing; the role's result is unchanged.

	rolePrompt(role, cwd, tmpDir) returns the path of the role's rules file ("" for none), passed as the rules-file flag
	(production: rolePromptFile). None (the default; tests) passes no rules file. A failure makes the role not ok.
	"""

	def __init__(self, cli, restrict, executor=None, timeoutSeconds=None, roleTimeouts=None, progressFor=None,
			rolePrompt=None, restrictReadOnly=None, restrictScoped=None, brokerFor=None):
		self.cli = cli
		self.restrict = restrict
		self.executor = executor if executor is not None else runProcessDefault
		self.timeoutSeconds = (timeoutSeconds if timeoutSeconds is not None
			else config.driverValue("driver_role_timeout_seconds"))
		self.roleTimeouts = (dict(roleTimeouts) if roleTimeouts is not None
			else config.driverValue("driver_role_timeout_seconds_by_role"))
		self.progressFor = progressFor
		self.restrictReadOnly = restrictReadOnly  # restrictReadOnly(cwd): the limits of a read-only role (driver_read_only_roles).
		# restrictScoped(cwd, subdirs): the limits of a role whose writable part is subdirs (driver_write_subdirs_by_role).
		self.restrictScoped = restrictScoped
		# A read-only role with a restrict but no restrictReadOnly fails closed: it never runs with write access.
		# A scoped role with no restrictScoped fails closed too: it never runs with the whole worktree writable.
		self.rolePrompt = rolePrompt  # (role, cwd, tmpDir) -> the rules file's path, or "" (rolePromptFile in production)
		# brokerFor(role, cwd, tmpDir): the TestBroker that runs the role's test requests while it runs, or None
		# (test_broker.brokerFor in production; None: no broker for any role).
		self.brokerFor = brokerFor

	def timeoutOf(self, role):
		"""The wall-clock seconds one process of role may run: its own entry in driver_role_timeout_seconds_by_role,
		else the default (timeoutSeconds)."""
		return self.roleTimeouts.get(role, self.timeoutSeconds)

	def recorderFor(self, role, cwd):
		"""The role's ProgressRecorder, or None when no progress record is kept for it."""
		if self.progressFor is None:
			return None
		try:
			sink = self.progressFor(cwd)
		except Exception:  # noqa: BLE001 - no sink means no record; the role still runs and keeps its result
			return None
		if sink is None:
			return None
		return ProgressRecorder(role, sink, config.driverValue("driver_progress_input_max_chars"))

	def runRole(self, role, promptMd, budgetUsd, cwd, resumeSession="", upgraded=False):
		"""resumeSession: the CLI session to continue ("" = a fresh run). Only a non-empty one is passed to the CLI adapter."""
		scopes = config.driverValue("driver_write_subdirs_by_role")
		try:
			if self.restrict is None:
				limits = role_limits.RoleLimits(None, None)
			elif role in config.driverValue("driver_read_only_roles"):
				if self.restrictReadOnly is None:
					return RoleResult(ok=False, message=f"{role}: no read-only limit for a read-only role: refusing")
				limits = self.restrictReadOnly(cwd)
			elif role in scopes:
				if self.restrictScoped is None:
					return RoleResult(ok=False, message=f"{role}: no scoped limit for a role with writable subdirectories: refusing")
				limits = self.restrictScoped(cwd, scopes[role])
			else:
				limits = self.restrict(cwd)
			limits = role_limits.forRole(limits, role)
		except Exception as error:  # noqa: BLE001 - any failure to restrict fails the role closed
			return RoleResult(ok=False, message=f"{role}: cannot restrict the role process: {error}")
		argvExtra = roleOptions(limits, resumeSession, upgraded)
		if self.rolePrompt is not None:
			tmpDir = limits.env.get("TMPDIR", "") if limits.env is not None else ""
			try:
				promptFile = self.rolePrompt(role, cwd, tmpDir)
			except Exception as error:  # noqa: BLE001 - rules that cannot be read fail the role closed
				return RoleResult(ok=False, message=f"{role}: cannot load the role's rules: {error}")
			if promptFile:
				argvExtra["appendSystemPromptFile"] = promptFile
		argv = self.cli.argv(role, promptMd, budgetUsd, **argvExtra)
		executorExtra = {}
		if limits.env is not None:  # the executor keeps its 4-argument form when there is no environment to set
			executorExtra["env"] = limits.env
		try:
			broker = self.startBroker(role, cwd, limits)
		except Exception as error:  # noqa: BLE001 - a role told to ask the driver for its tests never runs without it
			return RoleResult(ok=False, message=f"{role}: cannot serve the role's test runs: {error}")
		try:  # from here on the broker is stopped on every way out, the progress record's setup included
			if broker is not None:
				executorExtra["env"] = {**limits.env, config.driverValue("driver_test_broker_env_var"): broker.clientPath}
			recorder = self.recorderFor(role, cwd)
			if recorder is not None:
				executorExtra["onLine"] = recorder.feed
				recorder.begin(resumeSession, effort=agentEffort(role, cwd), override=bool(repairModelArgs(upgraded)))
			completed = self.executor(argv, cwd, self.timeoutOf(role), limits.preexec, **executorExtra)
		finally:
			if broker is not None:
				broker.stop()
		return self.cli.normalize(role, completed.returncode, completed.stdout, completed.stderr)

	def startBroker(self, role, cwd, limits):
		"""The started TestBroker of role (brokerFor), or None when the role has none or there is no environment."""
		if self.brokerFor is None or limits.env is None:
			return None
		broker = self.brokerFor(role, cwd, limits.env.get("TMPDIR", ""))
		if broker is not None:
			broker.start()
		return broker


def productionLimits(executor):
	"""The three limit arguments of a RoleRunner for executor (a command): a writing role's, a read-only role's and a scoped
	role's. The flow and the LLM rehearsal both take them from here, so the rehearsal checks the limits the flow has."""
	return {
		"restrict": lambda cwd: role_limits.executorLimits(cwd, executor),
		"restrictReadOnly": lambda cwd: role_limits.executorLimits(cwd, executor, readOnly=True),
		"restrictScoped": lambda cwd, subdirs: role_limits.executorLimits(cwd, executor, writeSubdirs=subdirs),
	}


def productionRunner():
	"""The default CLI uses role_limits.executorLimits. A local builder uses a private OpenCode sandbox.
	A limit that cannot be applied makes the role not ok (a RoleResult the graph routes on), never an unrestricted run.
	The progress record goes to progressSinkFor (under the common git dir, which the role cannot write)."""
	from driver import test_broker
	from driver.opencode import OpenCodeRunner, RuntimeRunner
	cli = ClaudeCliAdapter()
	runner = RuntimeRunner(cli, progressFor=progressSinkFor, rolePrompt=rolePromptFile, brokerFor=test_broker.brokerFor,
		**productionLimits(cli.command))
	for role, profile in config.runtimeProfiles().items():
		if profile["runtime"] == "opencode":
			if (role not in ("qa", "developer") or role in config.driverValue("driver_read_only_roles")
					or role in config.driverValue("driver_write_subdirs_by_role")):
				raise config.ConfigError("OpenCode supports only qa and developer")
			runner.roleRuntimes[role] = OpenCodeRunner(profile)
	return runner
