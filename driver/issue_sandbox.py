"""Sandbox for the GitHub issue analyzer.

The analyzer runs as a child of bubblewrap. In production that bubblewrap is started by the coverage gate's seccomp
filter (the policy OpenCode uses, named in the home's gate_sandbox settings). Inside: a fresh user, PID, IPC, network
and
mount namespace; only /usr and the two files of the analysis mounted; a clean environment; Landlock. Its channels to the
host are its stdin (the Issue title and body), one inherited socket (it asks, the host answers with the reply and ends
the
channel) and its stdout (the summary text the host validates). The host keeps every credential and makes the one fixed
inference call; it never runs that call itself when the sandbox is not there.

Every failure is a SandboxError with one fixed code. Nothing the analyzer writes to stderr is read, and nothing it
writes
is printed. This module must not import driver.issue_gateway: the test seams are set here, in the test's own process.
"""

import contextlib
import json
import os
import signal
import socket
import subprocess
import threading

from driver import landlock_rules, project_test_command
from driver.config import ConfigError, runtimeValue
from driver.deadline import runBounded

SECCOMP_POLICY = "opencode"  # the filter the home's gate_sandbox settings name for the OpenCode sandbox
BASE_ARGS = ["--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session", "--clearenv",
	"--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
	"--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--chdir", "/tmp"]
SANDBOX_ENV = {"PATH": "/usr/bin:/bin"}  # the host's environment (keys, tokens, sockets) never reaches the sandbox
ASK_MAX_BYTES = 64
PYTHON = "/usr/bin/python3"
ANALYZER_EXIT_CODES = {3: "isolation-no-seccomp", 4: "isolation-no-landlock"}  # the analyzer's own checks, before ask
ANALYZER_REPLY_EXIT_CODES = {6: "inference-format"}  # the analyzer's finding about the model's reply, after ask

# Only the test launcher may replace these in its own process. They cannot be set through argv, environment
# or config. With BWRAP_PROGRAM unset, the coverage gate starts the configured bwrap under seccomp.
# Replacing BWRAP_PROGRAM replaces the entire launcher.
ANALYZER_PROGRAM = os.path.join(os.path.dirname(os.path.abspath(__file__)), "issue_gateway_analyst.py")
LANDLOCK_RULES_PROGRAM = os.path.abspath(landlock_rules.__file__)
BWRAP_PROGRAM = None


class SandboxError(Exception):
	"""The analysis could not run or did not finish cleanly. `code` is a fixed word."""

	def __init__(self, code):
		super().__init__(code)
		self.code = code


def gateSettings():
	"""The coverage gate module and the home's gate_sandbox settings. An unreadable setting means no sandbox."""
	qg = project_test_command.hookLibrary()
	try:
		return qg, qg.homeconfig.load("gate_sandbox")
	except (KeyError, qg.homeconfig.ConfigError) as error:
		raise SandboxError("isolation-no-seccomp") from error


def bubblewrapPath():
	"""The bubblewrap program the sandbox runs: the test seam's, else the home's configured bwrap_path."""
	if BWRAP_PROGRAM is not None:
		return BWRAP_PROGRAM
	return gateSettings()[1]["bwrap_path"]


def isExecutableFile(path):
	"""The rule of the gate's bwrap_path: an absolute path to an executable file (never a PATH lookup)."""
	return os.path.isabs(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def namespacesMade(program):
	"""Whether `program` can run /usr/bin/true in the namespaces the sandbox needs."""
	try:
		seconds = runtimeValue("driver_issue_gateway_sandbox_probe_seconds")
	except (ConfigError, KeyError) as error:
		raise SandboxError("config") from error
	try:
		# nosemgrep: dangerous-subprocess-use-audit — configured bwrap path and constants as argv, shell=False.
		done = subprocess.run([program, *BASE_ARGS, "--", "/usr/bin/true"], env=SANDBOX_ENV, stdin=subprocess.DEVNULL,
			stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=seconds, check=False)
	except (OSError, subprocess.TimeoutExpired):
		return False
	return done.returncode == 0


def seccompMissing():
	"""Only production has a filter to miss: a replaced bubblewrap replaces the gate too."""
	if BWRAP_PROGRAM is not None:
		return False
	qg, _ = gateSettings()
	return qg.coverageGateProblem(qg.coverageGate()) is not None


def unavailableCapability():
	"""The first capability this host lacks, in a fixed order, or None. Asked before the analyzer starts (plan E07)."""
	program = bubblewrapPath()
	if not isExecutableFile(program):
		return "bubblewrap"
	if not namespacesMade(program):
		return "namespaces"
	if landlock_rules.abiVersion() < landlock_rules.MIN_ABI:
		return "landlock"
	if seccompMissing():
		return "seccomp"
	return None


def launcher():
	"""The program that starts the analyzer's sandbox: the coverage gate around the configured bwrap, or the test seam's
	program alone."""
	if BWRAP_PROGRAM is not None:
		return [BWRAP_PROGRAM]
	qg, settings = gateSettings()
	return [qg.coverageGate(), qg.SECCOMP_EXEC, "--for", SECCOMP_POLICY, settings["bwrap_path"]]


def launchArgv(channelFd):
	"""The sandbox line; the channel's descriptor number is the analyzer's last argument, as its probes expect."""
	return [*launcher(), *BASE_ARGS,
		"--ro-bind", ANALYZER_PROGRAM, ANALYZER_PROGRAM,
		"--ro-bind", LANDLOCK_RULES_PROGRAM, LANDLOCK_RULES_PROGRAM,
		# the parents bwrap made for the two binds would be writable; after them, both file systems become read-only
		"--remount-ro", "/tmp", "--remount-ro", "/",
		"--", PYTHON, "-I", "-B", ANALYZER_PROGRAM, str(channelFd)]


def terminateAnalyzer(process):
	if process.poll() is None:
		process.kill()
	process.wait()
	for pipe in (process.stdin, process.stdout):
		pipe.close()


def closeChannel(channel):
	channel.close()


def release(process, channel):
	"""Cleanup on every path. A failing step never changes the outcome already decided (plan F06)."""
	for step, target in ((terminateAnalyzer, process), (closeChannel, channel)):
		# the refusal or result stays as decided; the failed step is not printed
		with contextlib.suppress(Exception):
			step(target)


class Analysis:
	"""One analyzer process and the host's ends of its channels. Leaving the block releases them."""

	def __init__(self, job):
		self._job = json.dumps(job).encode("ascii")
		self._host, child = socket.socketpair()
		try:
			# nosemgrep: dangerous-subprocess-use-audit — sandbox argv, shell=False; the Issue goes through stdin only.
			self._process = subprocess.Popen(launchArgv(child.fileno()), pass_fds=(child.fileno(),),
				env=SANDBOX_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
		except OSError as error:
			self._host.close()
			raise SandboxError("isolation-failed") from error
		finally:
			child.close()
		self._reader = self._host.makefile("rb")

	def __enter__(self):
		return self

	def __exit__(self, *exc):
		release(self._process, self._host)
		return False

	def converse(self, performRequest, outputLimit):
		"""The analyzer reads the job, asks once, gets the host's reply (empty when the request failed), and prints the
		summary text. Returns that text; the caller validates it."""
		body = b""
		try:
			self._sendJob()
			# any bytes ask, and what they say is ignored; only the end of the channel means it never asked
			if not self._reader.readline(ASK_MAX_BYTES):
				raise SandboxError(self._startFailure())
			body = performRequest()
		finally:
			self._answer(body)
		output = self._process.stdout.read(outputLimit + 1)
		if len(output) > outputLimit:
			raise SandboxError("isolation-output-too-large")
		status = self._process.wait()
		if status:
			raise SandboxError(ANALYZER_REPLY_EXIT_CODES.get(status, "isolation-output"))
		try:
			return output.decode("utf-8")
		except UnicodeDecodeError as error:
			raise SandboxError("isolation-output") from error

	def _sendJob(self):
		try:
			self._process.stdin.write(self._job)
			self._process.stdin.close()
		except OSError as error:
			raise SandboxError(self._startFailure()) from error

	def _answer(self, body):
		"""The reply, then the end of the channel. A closed channel is left to the exit code to report."""
		try:
			self._host.sendall(body)
			self._host.shutdown(socket.SHUT_WR)
		except OSError:
			pass

	def _startFailure(self):
		"""The analyzer ended before it asked: its own capability check names the missing part, else it failed."""
		return ANALYZER_EXIT_CODES.get(self._process.wait(), "isolation-failed")


@contextlib.contextmanager
def terminationAsInterrupt():
	"""SIGTERM raises KeyboardInterrupt in the main thread, so the analyzer is released on the way out (plan F04). The
	previous handler is restored after the analysis."""
	if threading.current_thread() is not threading.main_thread():
		yield
		return

	def interrupt(signum, frame):
		raise KeyboardInterrupt()

	previous = signal.signal(signal.SIGTERM, interrupt)
	try:
		yield
	finally:
		signal.signal(signal.SIGTERM, previous)


def runAnalysis(job, performRequest, outputLimit, deadline):
	"""The analysis of one Issue. Raises SandboxError with a fixed code, or TimeoutError when the deadline passes; the
	analyzer is released on every path. `performRequest()` makes the one fixed inference call and
	returns its reply bytes."""
	missing = unavailableCapability()
	if missing:
		raise SandboxError(f"isolation-no-{missing}")
	with terminationAsInterrupt(), Analysis(job) as analysis:
		return runBounded(lambda: analysis.converse(performRequest, outputLimit), deadline)
