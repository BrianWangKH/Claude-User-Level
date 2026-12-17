#!/usr/bin/env python3
"""A test log that names what it tested, and the check of one (a session tool: an agent runs it in any repo as
`python3 ~/.claude/scripts/suite-log.py`, its entry point): the full suite runs once per state of the tree, and whoever
reviews checks the log instead of running the suite again. Imports only the standard library, config/ (homeconfig)
the home's scripts/ (sandbox_placeholder.py, branch_change.py), never hooks/: a sandboxed session can't read it.

Usage (from anywhere inside the checkout under test):
  suite-log.py run <log> -- <command>...
      Writes the header to a new <log> (an existing one is refused: a log is never overwritten), runs the command
      (the repo's own test command, with its own limits) in a process group of its own with its stdout and stderr
      appended to <log> and still shown, ends the log with `suite-log exit: <code>` on a line of its own and exits
      with the command's exit code (128 + the signal's number when a signal ended it). The header, one fact per line:
        suite-log commit: <HEAD's commit>
        suite-log tree: clean | dirty      (dirty: a tracked file differs from HEAD, or an untracked file exists)
        suite-log fingerprint: <the content fingerprint, below>
        suite-log command: <the command as given, shell-quoted, on one line>
        suite-log at: <local time with its UTC offset>
      A fact that can't be read is `none (<why>)` (outside a git checkout): the header never stops the run.
      What can go wrong while it runs, each its own case:
      - the command can't start: the log says so, exit 1;
      - the reader of this tool's stdout may be gone (`... | head`): the showing stops, the log is written to its end;
      - the log can't be written: the command's group is stopped (SIGTERM, SIGKILL when it hasn't ended
        suite_log_output_grace_seconds later) and waited for, exit 1;
      - a SIGTERM, SIGINT or SIGHUP to this tool: passed to the command's whole group, the log records the exit;
      - the command has exited but a process it left behind keeps its output open: what is already written is
        read, then home.json hooks suite_log_output_grace_seconds later the log gets a `suite-log note:` line saying
        so and its exit line (the process left behind is not this tool's to stop).
      The command is always waited for.
  suite-log.py check <log>     (from inside the checkout the log is about)
      One line per fact, `PASS <fact>: ...` or `FAIL <fact>: <why>`:
        header       every header line is there once (a log of two runs, or of another program, fails)
        fingerprint  the log's is the checkout's now
        exit         the log ends with `suite-log exit: 0` (a log cut off before its end has none)
        summary      every pytest count line the command wrote (`N passed, ... in Ns`, `no tests ran in Ns`) is a
                     pass (passes, no failed or error count), and the last line it wrote is one. The fact says
                     how many count lines the log holds: a command that runs several test invocations has several,
                     and an earlier one that failed is never hidden by a later pass. The log can't tell a count
                     line a test printed (captured output shown on a failure, or with -s) from pytest's own: it is
                     read as one, so a failing-looking one fails the check and a passing-looking one shows in the
                     number.
        skips        the skips the count lines count are all listed (`SKIPPED [n] <where>: <reason>`, pytest -rs)
                     and each has a reason: one whose reason is empty fails, named by its <where>, since nobody
                     can judge it. No judgement on a reason that is there: the reader judges.
      then `info` lines, shown and never judged: the logged command; a `suite-log note:` of the run; the
      deselected, xfailed and xpassed totals of the count lines when there are any (a deselection can come from
      addopts or PYTEST_ADDOPTS, which the command doesn't show); and that ignored files are not in the
      fingerprint. Then every skip whole on a `skip:` line (one without a reason as `(no reason given)`), and
      `RESULT: PASS` or `RESULT: FAIL`.
      Not checked: whether the logged command is the repo's full test command. A repo states that command in prose
      (its CLAUDE.md, its project-flow skill), nowhere a program can compare with, so the command is shown for the
      reader to judge. The summary and skips facts read pytest's output only: another runner's log fails them.
      The log is plain text: the check ties it to the tree and shows what it holds, it can't prove nobody edited it.

The content fingerprint: a hash over the sorted (path, entry) of every path of the working tree git tracks or doesn't
ignore (`git ls-files`: cached, plus others with --exclude-standard). The entry of a regular file is its executable
bit and the hash of its content; of a symlink its target text, never followed; of a nested git repository (a
checked-out submodule, or an untracked repository git lists as one directory) the fingerprint of its own working
tree, by the same rule; of a submodule that isn't checked out, that fact; of anything else (a FIFO, a device) its
file type, never opened. A tracked file deleted in the working tree is absent. It needs no diff base and stays the
same when that content is staged or committed; it changes when a file's content, type or executable bit changes, or
a file is added, removed or renamed, in a nested repository too. Left out: ignored files (so a change to one since
the run doesn't show: the check says so), the hooks' state directory, the log file itself, and sandbox placeholders
(an untracked file that is empty and not writable, or an untracked special file: isPlaceholder of the home's
scripts/sandbox_placeholder.py). A path that can't be read leaves
the run without a fingerprint (`none (<why>)`), which the check fails. Reading it writes nothing into the
repository.

Exit: run, the command's exit code, 1 when the log exists or can't be written, a setting can't be read or the
command can't start; check, 0 every fact holds, 1 a fact fails or the log can't be read; 2 usage.
Fails: closed — a log without a header, cut off before its end, or of another state of the tree is a FAIL.
"""

import argparse
import contextlib
import hashlib
import os
import re
import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "config"))  # homeconfig
sys.path.insert(0, HERE)  # sandbox_placeholder, branch_change
import branch_change  # noqa: E402
import homeconfig  # noqa: E402
from sandbox_placeholder import isPlaceholder  # noqa: E402

NAME = "suite-log"
PREFIX = "suite-log "
KEYS = ("commit", "tree", "fingerprint", "command", "at")
EXIT_KEY, NOTE_KEY = "exit", "note"
NONE = "none"
PASS, FAIL = "PASS", "FAIL"
READ_ERRORS = (branch_change.Unusable, OSError, subprocess.CalledProcessError)
FINGERPRINT = re.compile(r"[0-9a-f]+")
# pytest's count line, with or without the `=====` it puts around it without -q
# nosemgrep: regex_dos — count entries are separated by a literal comma and the final phrase; 100k adversarial entries completed under 3s.
ANY_COUNT = re.compile(r"^(?:no tests ran|\d+ [a-z]+(?:, \d+ [a-z]+)*) in \d+(?:\.\d+)?s\b")
PASSING_COUNT = re.compile(r"^\d+ passed\b")
BAD_COUNT = re.compile(r"\b\d+ (?:failed|errors?)\b")
SKIPPED_COUNT = re.compile(r"\b(\d+) skipped\b")
SHOWN_COUNTS = ("deselected", "xfailed", "xpassed")
SKIPPED = re.compile(r"^SKIPPED \[(\d+)\] ([^:]+:\d+): ?(.*)$")
DECORATION = "= "
OWNER_EXECUTE = stat.S_IXUSR  # the one mode bit git records
FORWARDED = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
READ_BYTES = 1 << 16
POLL_SECONDS = 1  # how often a command that writes nothing is looked at, to see that it has exited


class LogUnwritable(Exception):
	"""A write to the log failed: the run can't be recorded."""


def now():
	"""The local time with its UTC offset (tests replace it)."""
	return datetime.now().astimezone()


def oneLine(error):
	return " ".join(str(error).split())


def untrackedPaths(root, leftOut):
	"""The untracked, non-ignored paths that count as content (a nested repository is one path ending in `/`):
	placeholders and the leftOut paths aside."""
	return [path for path in branch_change.untracked(root)
		if path not in leftOut and not isPlaceholder(os.path.join(root, path))]


def contentHash(path):
	digest = hashlib.sha256()
	with open(path, "rb") as f:
		for block in iter(lambda: f.read(READ_BYTES), b""):
			digest.update(block)
	return digest.hexdigest()


def nestedEntry(directory, leftOut):
	"""The entry of a directory git lists as one path: the fingerprint of the repository checked out there, or
	that none is (a submodule not checked out: git then answers for the repository around it)."""
	try:
		top = branch_change.git(directory, "rev-parse", "--show-toplevel").strip()
	except subprocess.CalledProcessError:
		top = ""
	if not top or os.path.realpath(top) != os.path.realpath(directory):
		return "repository not checked out"
	return f"repository {fingerprintOf(directory, leftOut)}"


def entryOf(root, path, leftOut):
	"""What the fingerprint holds of one listed path (module doc), or None when it isn't in the working tree (a
	tracked file deleted there). Only a regular file is ever opened."""
	full = os.path.join(root, path.rstrip("/"))
	try:
		mode = os.lstat(full).st_mode
	except FileNotFoundError:
		return None
	if stat.S_ISLNK(mode):
		return f"link {os.readlink(full)}"
	if stat.S_ISDIR(mode):
		inside = path.rstrip("/") + "/"
		return nestedEntry(full, tuple(entry[len(inside):] for entry in leftOut if entry.startswith(inside)))
	if not stat.S_ISREG(mode):
		return f"special {stat.filemode(mode)[0]}"
	return f"{'x' if mode & OWNER_EXECUTE else '-'} {contentHash(full)}"


def fingerprintOf(root, leftOut=()):
	"""The content fingerprint of the checkout at root (module doc), the repo-relative leftOut paths aside."""
	tracked = {path for path in branch_change.git(root, "ls-files", "--cached", "-z").split("\0") if path}
	digest = hashlib.sha256()
	for path in sorted((tracked | set(untrackedPaths(root, leftOut))) - set(leftOut)):
		entry = entryOf(root, path, leftOut)
		if entry is not None:
			digest.update(f"{path.rstrip('/')}\0{entry}\n".encode("utf-8", "surrogateescape"))
	return digest.hexdigest()[:20]


def commitOf(root):
	return branch_change.git(root, "rev-parse", "HEAD").strip()


def treeState(root, leftOut=()):
	"""`clean` when no tracked file differs from HEAD and no untracked path counts as content, else `dirty`."""
	return "dirty" if branch_change.differingPaths(root, "HEAD") or untrackedPaths(root, leftOut) else "clean"


def stated(read, *args):
	"""A header fact read(*args), or `none (<why>)` when it can't be read."""
	try:
		return read(*args)
	except READ_ERRORS as error:
		return f"{NONE} ({oneLine(error)})"


def logInside(root, logPath):
	"""The log's repo-relative path as the paths the fingerprint leaves out: empty when it is outside the checkout."""
	try:
		return (branch_change.repoPath(root, os.path.abspath(logPath), root),)
	except ValueError:
		return ()


def treeFacts(directory, logPath):
	"""The commit, tree and fingerprint facts of the checkout holding directory."""
	try:
		root = branch_change.checkoutRoot(directory)
	except branch_change.Unusable as error:
		return dict.fromkeys(("commit", "tree", "fingerprint"), f"{NONE} ({oneLine(error)})")
	leftOut = logInside(root, logPath)
	return {"commit": stated(commitOf, root), "tree": stated(treeState, root, leftOut),
		"fingerprint": stated(fingerprintOf, root, leftOut)}


def commandText(command):
	"""The command on one line: shell-quoted, a line break inside an argument shown as \\n or \\r."""
	return shlex.join(command).replace("\n", "\\n").replace("\r", "\\r")


def headerLines(directory, logPath, command):
	"""The header (module doc) of a run of command started in directory, logged to logPath."""
	facts = {**treeFacts(directory, logPath), "command": commandText(command), "at": now().isoformat(timespec="seconds")}
	return [f"{PREFIX}{key}: {facts[key]}" for key in KEYS]


class Recorder:
	"""Where a run's bytes go: always the log (LogUnwritable when that fails), and the shown stream until it fails
	(its reader is gone: the showing stops, the run goes on). endsLine: whether the last byte written ended a line."""

	def __init__(self, log, shown):
		self.log, self.shown, self.endsLine = log, shown, True

	def write(self, data):
		try:
			self.log.write(data)
			self.log.flush()
		except OSError as error:
			raise LogUnwritable(oneLine(error)) from error
		self.endsLine = data.endswith(b"\n")
		self.show(data)

	def show(self, data):
		if self.shown is None:
			return
		try:
			self.shown.write(data)
			self.shown.flush()
		except OSError:
			self.shown = None


def stopGroup(proc, signum):
	"""Send signum to the command's whole process group (it leads one of its own); gone already is fine."""
	try:
		os.killpg(proc.pid, signum)
	except ProcessLookupError:
		pass


class Forwarding:
	"""The stop signal (SIGTERM, SIGINT or SIGHUP) this process got, and the command it is passed to once there is
	one. The handlers are in place before the command starts, so a signal that comes first is kept (the first one
	wins) and passed to the new group as soon as started() has it. signum: None until one came."""

	def __init__(self):
		self.proc, self.signum = None, None

	def onSignal(self, signum, _frame):
		if self.signum is None:
			self.signum = signum
		if self.proc is not None:
			stopGroup(self.proc, signum)

	def started(self, proc):
		self.proc = proc
		if self.signum is not None:
			stopGroup(proc, self.signum)


@contextlib.contextmanager
def forwarding():
	"""A Forwarding that has the stop signals while the block runs; the handlers before it are back after."""
	forwarder = Forwarding()
	previous = {sig: signal.signal(sig, forwarder.onSignal) for sig in FORWARDED}
	try:
		yield forwarder
	finally:
		for sig, handler in previous.items():
			signal.signal(sig, handler)


def copyOutput(proc, recorder, graceSeconds):
	"""Record what the command writes as it comes, until its output closes; True when it was still open
	graceSeconds after the command itself exited (a process it left behind holds it)."""
	fd, exitedAt = proc.stdout.fileno(), None
	while True:
		if exitedAt is None and proc.poll() is not None:
			exitedAt = time.monotonic()
		left = POLL_SECONDS if exitedAt is None else exitedAt + graceSeconds - time.monotonic()
		if left <= 0:
			return True
		if select.select([fd], [], [], min(left, POLL_SECONDS))[0]:
			block = os.read(fd, READ_BYTES)
			if not block:
				return False
			recorder.write(block)


def exitCodeOf(code):
	"""A process's exit code as a shell gives it: 128 + the signal's number when a signal ended it."""
	return code if code >= 0 else 128 - code


def recordedRun(proc, recorder, graceSeconds):
	"""The started command's output and end recorded (module doc); its exit code as a shell gives it."""
	stillOpen = copyOutput(proc, recorder, graceSeconds)
	code = exitCodeOf(proc.wait())
	ending = "" if recorder.endsLine else "\n"
	if stillOpen:
		ending += (f"{PREFIX}{NOTE_KEY}: the output was still open {graceSeconds} s after the command exited (a process "
			"it left behind holds it); the log stops here\n")
	recorder.write(f"{ending}{PREFIX}{EXIT_KEY}: {code}\n".encode())
	return code


def startedCommand(command, forwarder, recorder):
	"""(the started command, None), or (None, the tool's exit code) when nothing was started: 128 + the signal's
	number when a stop signal came first, 1 when the command can't start."""
	if forwarder.signum is not None:
		return None, exitCodeOf(-forwarder.signum)
	try:
		# nosemgrep: dangerous-subprocess-use-audit — runs the caller's suite argv directly; shell parsing is disabled.
		proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
	except OSError as error:
		recorder.write(f"{NAME}: the command can't start: {oneLine(error)}\n".encode())
		print(f"{NAME}: the command can't start: {oneLine(error)}", file=sys.stderr)
		return None, 1
	forwarder.started(proc)
	return proc, None


def runLogged(log, header, command, shown, graceSeconds):
	"""Write header to the open log, run command recorded into it (module doc); the tool's exit code. The stop
	signals are forwarded from before the command starts until it is stopped and waited for."""
	recorder = Recorder(log, shown)
	proc = None
	with forwarding() as forwarder:
		try:
			recorder.write(header)
			proc, code = startedCommand(command, forwarder, recorder)
			if proc is not None:
				return recordedRun(proc, recorder, graceSeconds)
			if forwarder.signum is not None:
				recorder.write(f"{PREFIX}{EXIT_KEY}: {code}\n".encode())
			return code
		except LogUnwritable as error:
			print(f"{NAME}: the log can't be written ({error}): the run is not recorded, and the command is stopped if it "
				"still runs", file=sys.stderr)
			return 1
		finally:
			if proc is not None:
				stopAndWait(proc, graceSeconds)
				proc.stdout.close()


def stopAndWait(proc, graceSeconds):
	"""The command is always waited for: one still running is stopped first (SIGTERM to its group, SIGKILL when it
	hasn't ended graceSeconds later)."""
	if proc.poll() is not None:
		return
	stopGroup(proc, signal.SIGTERM)
	try:
		proc.wait(timeout=graceSeconds)
	except subprocess.TimeoutExpired:
		stopGroup(proc, signal.SIGKILL)
		proc.wait()


def run(logPath, command, directory, shown):
	"""The run subcommand (module doc); its exit code."""
	try:
		graceSeconds = homeconfig.load("hooks")["suite_log_output_grace_seconds"]
	except (homeconfig.ConfigError, KeyError) as error:
		print(f"{NAME}: settings: {oneLine(error)}; nothing run", file=sys.stderr)
		return 1
	header = ("\n".join(headerLines(directory, logPath, command)) + "\n").encode("utf-8", "surrogateescape")
	try:
		# nosemgrep: open-never-closed — the returned handle is immediately managed by the `with log` block below.
		log = open(logPath, "xb")
	except OSError as error:
		print(f"{NAME}: {logPath}: not written ({oneLine(error)}); a log is never overwritten", file=sys.stderr)
		return 1
	with log:
		return runLogged(log, header, command, shown, graceSeconds)


def valuesOf(logLines, key):
	"""The values of the log's `suite-log <key>:` lines, in order (one in a sound log)."""
	start = f"{PREFIX}{key}: "
	return [line[len(start):].strip() for line in logLines if line.startswith(start)]


def single(values):
	return values[0] if len(values) == 1 else None


def headerFact(header):
	if not any(header.values()):
		return f"{FAIL} header: no suite-log lines: not a log of `suite-log.py run`"
	problems = [f"no `{PREFIX}{key}:` line" for key in KEYS if not header[key]]
	problems += [f"{len(header[key])} `{PREFIX}{key}:` lines (one log per run)" for key in KEYS if len(header[key]) > 1]
	if problems:
		return f"{FAIL} header: {'; '.join(problems)}"
	return f"{PASS} header: commit {header['commit'][0]}, tree {header['tree'][0]}, at {header['at'][0]}"


def fingerprintFact(header, directory, logPath):
	logged = single(header["fingerprint"])
	if logged is None:
		return f"{FAIL} fingerprint: the log has no single fingerprint line"
	if not FINGERPRINT.fullmatch(logged):
		return f"{FAIL} fingerprint: the log has {logged}: its run couldn't fingerprint the tree"
	try:
		root = branch_change.checkoutRoot(directory)
		current = fingerprintOf(root, logInside(root, logPath))
	except READ_ERRORS as error:
		return f"{FAIL} fingerprint: the tree has none now ({oneLine(error)})"
	if logged != current:
		return f"{FAIL} fingerprint: the log has {logged}, the tree now has {current}: the content changed since the run"
	return f"{PASS} fingerprint: {logged}, the tree's now"


def nonBlank(logLines):
	return [line.strip() for line in logLines if line.strip()]


def exitFact(logLines):
	codes, lines = valuesOf(logLines, EXIT_KEY), nonBlank(logLines)
	if not codes:
		return f"{FAIL} exit: no `{PREFIX}{EXIT_KEY}:` line: the log was cut off before the command ended"
	if len(codes) > 1 or lines[-1] != f"{PREFIX}{EXIT_KEY}: {codes[0]}":
		return f"{FAIL} exit: the `{PREFIX}{EXIT_KEY}:` line is not the log's one last line"
	if codes[0] != "0":
		return f"{FAIL} exit: the command exited {codes[0]}"
	return f"{PASS} exit: 0"


def outputLines(logLines):
	"""The non-blank lines the command wrote: the log's without its suite-log lines."""
	return [line for line in nonBlank(logLines) if not line.startswith(PREFIX)]


def isCount(line):
	"""Whether line is a pytest count line, passing or not."""
	return bool(ANY_COUNT.match(line.strip(DECORATION)))


def isPassingCount(line):
	"""Whether line is pytest's count line of a run with passes and no failure or error."""
	count = line.strip(DECORATION)
	return isCount(line) and bool(PASSING_COUNT.match(count)) and not BAD_COUNT.search(count)


def summaryFact(output):
	"""The summary fact (module doc): every count line a pass, and the last output line one of them."""
	counts = [line for line in output if isCount(line)]
	problems = [f"a count line that is no pass: {line}" for line in counts if not isPassingCount(line)]
	if not output:
		problems.append("the command wrote nothing")
	elif not isPassingCount(output[-1]):
		problems.append(f"the last line is no passing count line: {output[-1]}")
	if problems:
		return f"{FAIL} summary: {len(counts)} count line(s); {'; '.join(problems)}"
	return f"{PASS} summary: {len(counts)} count line(s), all passing; last: {output[-1]}"


def countTotal(output, pattern):
	"""The sum of pattern's number over the output's count lines."""
	found = (pattern.search(line) for line in output if isCount(line))
	return sum(int(match.group(1)) for match in found if match)


def skipFacts(output):
	"""The skips fact, then one `skip:` line per SKIPPED line of the command's output (module doc)."""
	listed = [match for match in (SKIPPED.match(line) for line in output) if match]
	listedCount = sum(int(match.group(1)) for match in listed)
	countedCount = countTotal(output, SKIPPED_COUNT)
	problems = []
	if countedCount != listedCount:
		problems.append(f"the summary counts {countedCount} skipped, the log lists {listedCount}: a skip is hidden "
			"(a run without -rs lists none)")
	problems += [f"a skip without a reason: {match.group(2)}" for match in listed if not match.group(3).strip()]
	if problems:
		fact = f"{FAIL} skips: {'; '.join(problems)}"
	else:
		fact = f"{PASS} skips: {listedCount} skipped, each listed below" if listedCount else f"{PASS} skips: none"
	return [fact, *(f"skip: [{match.group(1)}] {match.group(2)}: {match.group(3).strip() or '(no reason given)'}"
		for match in listed)]


def infoLines(header, logLines, output):
	"""The lines shown for the reader and never judged (module doc)."""
	logged = single(header["command"])
	shown = logged if logged is not None else "(no single command line)"
	lines = [f"info command: {shown} (not checked: the reader judges whether it is the repo's full test command)"]
	lines += [f"info note: {note}" for note in valuesOf(logLines, NOTE_KEY)]
	for name in SHOWN_COUNTS:
		total = countTotal(output, re.compile(rf"\b(\d+) {name}\b"))
		if total:
			lines.append(f"info {name}: {total} (not judged)")
	return [*lines, "info ignored: files git ignores are not in the fingerprint; a change to one since the run doesn't show"]


def check(logText, directory, logPath):
	"""The check's lines (module doc) for a log's text against the checkout holding directory."""
	logLines = logText.splitlines()
	header = {key: valuesOf(logLines, key) for key in KEYS}
	output = outputLines(logLines)
	fact, *skips = skipFacts(output)
	return [headerFact(header), fingerprintFact(header, directory, logPath), exitFact(logLines), summaryFact(output),
		fact, *infoLines(header, logLines, output), *skips]


def checked(logPath, directory):
	"""The check subcommand; its exit code."""
	try:
		with open(logPath, encoding="utf-8", errors="replace") as f:
			logText = f.read()
	except OSError as error:
		print(f"{NAME}: {error}", file=sys.stderr)
		return 1
	lines = check(logText, directory, logPath)
	holds = not any(line.startswith(f"{FAIL} ") for line in lines)
	print("\n".join([*lines, f"RESULT: {'PASS' if holds else 'FAIL'}"]))
	return 0 if holds else 1


def quietStdout():
	"""Point this process's stdout at the null device, so the interpreter's own last flush can't fail on a reader
	that is gone and change the exit code."""
	try:
		os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
	except (OSError, ValueError):
		pass


def main(argv, directory=None):
	parser = argparse.ArgumentParser(description="Run a test command into a log that names what it tested, or check one.")
	commands = parser.add_subparsers(dest="action", required=True)
	running = commands.add_parser("run", help="run a command, its output logged under a header")
	running.add_argument("log", help="the log to write (must not exist)")
	running.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command and its arguments")
	checking = commands.add_parser("check", help="check a log against the tree as it is now")
	checking.add_argument("log", help="a log `run` wrote")
	args = parser.parse_args(argv)
	directory = directory or os.getcwd()
	if args.action == "check":
		return checked(args.log, directory)
	command = args.command[1:] if args.command[:1] == ["--"] else args.command
	if not command:
		parser.error("run: no command after `--`")
	sys.stdout.flush()
	code = run(args.log, command, directory, sys.stdout.buffer)
	quietStdout()
	return code


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
