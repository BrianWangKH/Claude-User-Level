"""Test runs a sandboxed role asks the driver for, so that no role writes the machine-wide suite ledger.

A role's sandbox cannot write hooks.suite_ledger_dir, and must not: one role could rewrite every other worker's CPU and
memory reservations. While a served role (serves: driver_test_broker_roles, on the claude runtime) runs, a TestBroker
answers the requests it drops in <its temp directory>/<driver_test_broker_dir_name>:

- the client (test_request_client.py, copied there as driver_test_broker_client_name with settings.json; the role finds
  it through driver_test_broker_env_var) writes <id>.request.json: {"tests": [paths or node ids], "language": name};
- the broker reads it (never through a link, at most driver_test_broker_max_request_bytes), removes it and checks it
  (parseRequest): only the worktree's own test files or directories, never an option; anything else is an error answer
  and nothing runs;
- runRequestedTests puts the packages the language needs into the worktree (packages.py) and runs the worktree's quality-gates
  test command (the gates' key, with {workers}) for those tests
  through qg_common.runGranted: the driver holds the ledger grant, the command runs in the gate sandbox with the worktree
  writable, and the whole output goes to a file of the driver's own;
- the broker writes <id>.output.txt and <id>.result.json into the request directory and the client prints the answer.

The directory is the role's to write, so the broker opens it once and works through that handle: a file it writes is
made under a new name and renamed over the answer's name (a link planted there is replaced, never followed). stop()
cancels a run in progress (the grant's wait and the command) and waits for the broker's thread.
"""

import json
import os
import pathlib
import re
import secrets
import stat
import sys
import tempfile
import threading

from driver import config, git, packages, project_test_command, topic_language, topic_tmp

IDENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
REQUEST_SUFFIX, RESULT_SUFFIX, OUTPUT_SUFFIX = ".request.json", ".result.json", ".output.txt"
REQUEST_KEYS = frozenset({"language", "tests"})
NODE_SEPARATOR = "::"  # a pytest node id: <path>::<name>; the path part is what is checked
SETTINGS_NAME = "settings.json"
CLIENT_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_request_client.py")
PASSED, FAILED, ERROR = "passed", "failed", "error"


class RequestError(ValueError):
	"""A request the broker refuses: nothing runs and the answer says why."""


def requestDirOf(tmpDir):
	return os.path.join(tmpDir, config.driverValue("driver_test_broker_dir_name"))


def serves(role):
	"""True when the driver runs role's tests for it: role is in driver_test_broker_roles and runs on claude."""
	if role not in config.driverValue("driver_test_broker_roles"):
		return False
	return config.runtimeProfiles().get(role, {}).get("runtime", "claude") == "claude"


def brokerFor(role, cwd, tmpDir):
	"""The TestBroker of a served role in the worktree cwd with its own temp directory tmpDir, or None."""
	return TestBroker(cwd, tmpDir) if tmpDir and serves(role) else None


def baseLanguages(worktree):
	"""The gate test commands as the topic's base commit has them (merge-base of HEAD and the target the worktree recorded
	at creation), never the worktree's quality file, which the served role can edit while it runs."""
	target = git.targetBranchOf(worktree, worktree)
	if target is None:
		raise project_test_command.TestCommandError("the worktree's target branch cannot be read, so its base is unknown")
	try:
		base = git.baseCommit(worktree, target)
	except git.GitError as error:
		raise project_test_command.TestCommandError(f"the base commit of {target} cannot be read: {error}") from error
	return project_test_command.gateTestLanguages(worktree, base)


def languageOf(name, languages):
	if name is None:
		if len(languages) == 1:
			return next(iter(languages))
		raise RequestError(f"name the language (--language): one of {', '.join(languages)}")
	if not isinstance(name, str) or name not in languages:
		raise RequestError(f"{name!r} is not a language with a test command here: {', '.join(languages)}")
	return name


def testOf(item, worktree):
	"""item when it names a test file or directory inside the worktree (a relative path, optionally with a node id)."""
	path = item.split(NODE_SEPARATOR, 1)[0]
	if not path or item.startswith("-") or "\0" in item or os.path.isabs(path) or ".." in pathlib.PurePosixPath(path).parts:
		raise RequestError(f"{item!r} is not a test path relative to the worktree")
	root = os.path.realpath(worktree)
	resolved = os.path.realpath(os.path.join(root, path))
	if os.path.commonpath([resolved, root]) != root or not os.path.exists(resolved):
		raise RequestError(f"{item!r} names no test file or directory inside the worktree")
	return item


def parseRequest(data, worktree, languages):
	"""(language, tests) of a request's bytes; RequestError for anything but the documented object."""
	try:
		request = json.loads(data)
	except (ValueError, RecursionError) as error:
		raise RequestError(f"the request is not JSON: {error}") from error
	if not isinstance(request, dict) or set(request) - REQUEST_KEYS:
		raise RequestError(f"a request is an object with only the keys {', '.join(sorted(REQUEST_KEYS))}")
	tests = request.get("tests", [])
	if not isinstance(tests, list) or not all(isinstance(item, str) for item in tests):
		raise RequestError("tests must be a list of paths or node ids")
	if len(tests) > config.driverValue("driver_test_broker_tests_max_count"):
		raise RequestError(f"at most {config.driverValue('driver_test_broker_tests_max_count')} tests per request")
	return languageOf(request.get("language"), languages), [testOf(item, worktree) for item in tests]


def relativeTo(item, worktree, cwd):
	"""A worktree-relative test path or node id, made relative to the command's directory. Checked again after the move:
	relpath normalises ./-x (or tests/-x run from tests) to -x, and the command reads an argument that starts with one
	of driver_test_broker_argument_prefixes as an option or an argument file (pytest's @file), so a role could change
	the driver's arguments with a file name; such an item is a ValueError (an error answer, nothing runs)."""
	path, separator, node = item.partition(NODE_SEPARATOR)
	moved = os.path.relpath(os.path.join(worktree, path), cwd) + separator + node
	if moved.startswith(tuple(config.driverValue("driver_test_broker_argument_prefixes"))):
		raise ValueError(f"{item!r} would reach the test command as the argument {moved!r}, not as a path")
	return moved


def runRequestedTests(worktree, language, langConfig, tests, outputFile, cancel):
	"""The answer for one checked request: the language's gate test command (quality-gates key test, {workers} granted by
	the ledger the driver holds: qg_common.runGranted) for tests, in the gate sandbox with the worktree writable; the whole
	output in outputFile. A command that never ran, or a cancel, is an error answer, never a pass."""
	qg = project_test_command.hookLibrary()
	key = config.driverValue("driver_test_command_keys")["test"]
	try:
		mapping = {**project_test_command.toolMapping(langConfig[key], f"languages.{language}.{key}"), "repo": worktree, "root": worktree}
		packages.place(worktree, worktree, topic_language.Language(language, langConfig, True), ())  # the role's own run, no gate
		argv = qg.expand(langConfig[key], {**mapping, **qg.KEEP_WORKERS})
		cwd = os.path.normpath(os.path.join(worktree, langConfig.get("cwd", ".")))
		if os.path.commonpath([cwd, os.path.normpath(worktree)]) != os.path.normpath(worktree):
			raise ValueError(f"the test command's directory {langConfig.get('cwd')!r} is outside the worktree")
		requested = [relativeTo(item, worktree, cwd) for item in tests]
		result = qg.runGranted([*argv, *requested], None, cwd, qg.commandEnv(langConfig, mapping),
			config.driverValue("driver_test_broker_timeout_seconds"), key, cancel=cancel, writable=[worktree],
			outputFile=outputFile)
	except (qg.NotStarted, qg.SandboxError, qg.Cancelled, project_test_command.TestCommandError, packages.PackagesMissing,
			git.GitError, KeyError, ValueError, OSError) as error:
		return {"status": ERROR, "message": f"{type(error).__name__}: {error}"}
	outcome = result.outcome
	if outcome.exitedWith([0]):
		status = PASSED
	elif isinstance(outcome, qg.Exited):
		status = FAILED
	else:
		return {"status": ERROR, "message": outcome.describe(), "tail": result.tail}
	return {"status": status, "outcome": outcome.describe(), "tail": result.tail, "workers": result.workers}


class TestBroker:
	"""Answers one role's test requests while it runs (module doc)."""

	def __init__(self, worktree, tmpDir, runTests=None, pollSeconds=None, languagesOf=None, outputMaxBytes=None):
		"""runTests, languagesOf: injected for tests (default runRequestedTests, baseLanguages)."""
		self.worktree = worktree
		self.directory = requestDirOf(tmpDir)
		self.clientPath = os.path.join(self.directory, config.driverValue("driver_test_broker_client_name"))
		self.runTests = runTests or runRequestedTests
		self.languagesOf = languagesOf or baseLanguages
		self.pollSeconds = pollSeconds if pollSeconds is not None else config.driverValue("driver_test_broker_poll_seconds")
		self.outputMaxBytes = (outputMaxBytes if outputMaxBytes is not None
			else config.driverValue("driver_test_broker_output_max_bytes"))
		self.stopping, self.cancel = threading.Event(), threading.Event()
		self.thread = None
		self.fd = None

	def prepare(self):
		"""Makes the request directory (a real directory of this user, opened without following a link) and installs the
		client with its settings."""
		try:
			os.mkdir(self.directory, 0o700)
		except FileExistsError:
			pass
		self.fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
		try:
			info = os.fstat(self.fd)
			if info.st_uid != os.getuid():
				raise topic_tmp.TmpDirError(f"{self.directory} is owned by uid {info.st_uid}, not {os.getuid()}: refused")
			with open(CLIENT_SOURCE, "rb") as handle:
				self.write(os.path.basename(self.clientPath), handle.read())
			self.write(SETTINGS_NAME, json.dumps({"poll_seconds": self.pollSeconds,
				"wait_max_seconds": config.driverValue("driver_test_broker_client_wait_max_seconds")}).encode())
		except BaseException:
			self.close()
			raise

	def start(self):
		self.prepare()
		self.thread = threading.Thread(target=self.loop, name="test-broker", daemon=True)
		self.thread.start()

	def loop(self):
		while not self.stopping.is_set():
			try:
				self.serveOnce()
			except OSError as error:
				sys.stderr.write(f"test-broker: cannot read {self.directory}: {error}\n")
			self.stopping.wait(self.pollSeconds)

	def stop(self):
		self.stopping.set()
		self.cancel.set()
		if self.thread is not None:
			self.thread.join()
		self.close()

	def running(self):
		return self.thread is not None and self.thread.is_alive()

	def close(self):
		if self.fd is not None:
			os.close(self.fd)
			self.fd = None

	def discard(self, name):
		"""Removes the entry name, whatever the role made it: a file or link is unlinked, a directory is renamed aside
		(it may not be empty) so it no longer looks like a request or blocks an answer."""
		try:
			os.unlink(name, dir_fd=self.fd)
		except FileNotFoundError:
			pass
		except OSError:
			os.rename(name, f".{name}.{secrets.token_hex(6)}.refused", src_dir_fd=self.fd, dst_dir_fd=self.fd)

	def write(self, name, data):
		"""data as the file name in the request directory: written under a new name, then renamed over name, so a link
		the role planted at name is replaced and never followed (a directory there is moved aside first)."""
		try:
			if stat.S_ISDIR(os.stat(name, dir_fd=self.fd, follow_symlinks=False).st_mode):
				self.discard(name)
		except FileNotFoundError:
			pass
		temporary = f".{name}.{secrets.token_hex(6)}.tmp"
		fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
		try:
			with os.fdopen(fd, "wb") as handle:
				handle.write(data)
			os.replace(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
		except BaseException:
			try:
				os.unlink(temporary, dir_fd=self.fd)
			except FileNotFoundError:
				pass
			raise

	def take(self, name):
		"""The bytes of the request file name, which is removed: never read through a link or from anything but a regular
		file, and refused unread past driver_test_broker_max_request_bytes."""
		limit = config.driverValue("driver_test_broker_max_request_bytes")
		try:
			fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
		except OSError as error:
			self.discard(name)
			raise RequestError(f"the request cannot be opened as a plain file: {error}") from error
		try:
			if not stat.S_ISREG(os.fstat(fd).st_mode):
				raise RequestError("the request is not a regular file")
			with os.fdopen(fd, "rb", closefd=False) as handle:
				data = handle.read(limit + 1)
		finally:
			os.close(fd)
			self.discard(name)
		if len(data) > limit:
			raise RequestError(f"the request is larger than {limit} bytes")
		return data

	def serveOnce(self):
		"""Answers every request now in the directory, oldest name first, each on its own: one entry that cannot be read
		or answered never holds up the others. The count of request names seen."""
		names = sorted(name for name in os.listdir(self.fd) if name.endswith(REQUEST_SUFFIX))
		for name in names:
			try:
				self.serveOne(name)
			except OSError as error:
				sys.stderr.write(f"test-broker: cannot answer {name}: {error}\n")
		return len(names)

	def serveOne(self, name):
		ident = name[: -len(REQUEST_SUFFIX)]
		if not IDENT.match(ident):
			self.discard(name)
			return
		try:
			result = self.answer(ident, name)
		except OSError as error:  # the request is gone by now: the client still gets an answer, never only a wait
			result = {"status": ERROR, "message": f"{type(error).__name__}: {error}"}
		self.write(ident + RESULT_SUFFIX, json.dumps(result).encode())

	def answer(self, ident, name):
		try:
			data = self.take(name)
			languages = self.languagesOf(self.worktree)
			language, tests = parseRequest(data, self.worktree, languages)
		except (RequestError, project_test_command.TestCommandError) as error:
			return {"status": ERROR, "message": str(error)}
		with tempfile.TemporaryDirectory(prefix="test-broker-") as private:  # the driver's own: the role cannot reach it
			output = os.path.join(private, "output.txt")
			try:
				result = self.runTests(self.worktree, language, languages[language], tests, output, self.cancel)
			except Exception as error:  # noqa: BLE001 - every request gets an answer; a failure is an error, never a pass
				return {"status": ERROR, "message": f"{type(error).__name__}: {error}"}
			if os.path.isfile(output):
				self.write(ident + OUTPUT_SUFFIX, self.cappedOutput(output))
				result = {**result, "output_file": os.path.join(self.directory, ident + OUTPUT_SUFFIX)}
		return result

	def cappedOutput(self, path):
		"""The first outputMaxBytes of the whole output, with a last line saying how much was left out."""
		size = os.path.getsize(path)
		with open(path, "rb") as handle:
			data = handle.read(self.outputMaxBytes)
		if size > self.outputMaxBytes:
			data += f"\n[test-broker: {size - self.outputMaxBytes} more bytes left out]\n".encode()
		return data
