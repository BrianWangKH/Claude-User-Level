"""The process control of a minor-fix run: the run's control record, the process groups its children were started in (recorded
so stop can reach them after a SIGKILL of the run), and the identity checks that keep stop from killing a process that is not
the run's.

A process is identified by its pid and its start time (field 22 of /proc/<pid>/stat, clock ticks since boot): a pid that a new
process reuses has another start time. A process group is killed only when it still has live members (zombies do not count)
and its leader, when the leader is alive, still has the recorded start time. The kernel does not reuse a pid while a process
group with that id exists, so a group that still has members is the group that was recorded.
"""

import contextlib
import fcntl
import json
import os
import signal
import time

from driver import config

STAT_GROUP_INDEX = 2  # field 5 (pgrp), counted from field 3 (state) = index 0 of the fields after the command name
STAT_START_INDEX = 19  # field 22 (starttime), counted the same way
GONE_STATES = ("Z", "X")  # a zombie or a dead process: not running, and not killable as the run's


def procFields(pid):
	"""The fields of /proc/<pid>/stat after the command name (field 3 is index 0), or None when pid is not a live process."""
	try:
		with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
			text = handle.read()
	except OSError:
		return None
	fields = text[text.rindex(")") + 2:].split()
	return None if fields[0] in GONE_STATES else fields


def startTimeOf(pid):
	"""The start time of the live process pid (clock ticks since boot), or None when pid is not a live process."""
	fields = procFields(pid)
	return None if fields is None else int(fields[STAT_START_INDEX])


def isRunning(record):
	"""True when the record's process is alive and is the process the record names (same pid, same start time)."""
	return bool(record) and record.get("start") is not None and startTimeOf(record["pid"]) == record["start"]


def groupMembers(pgid):
	"""The live processes of the process group pgid, this process excluded."""
	members = []
	for name in os.listdir("/proc"):
		if not name.isdigit() or int(name) == os.getpid():
			continue
		fields = procFields(int(name))
		if fields is not None and int(fields[STAT_GROUP_INDEX]) == pgid:
			members.append(int(name))
	return members


def killGroupIfOurs(pgid, start):
	"""SIGKILL to the process group pgid when it has live members and its leader, if alive, has the recorded start time. True when
	the group was signalled."""
	if pgid <= 1 or pgid == os.getpgid(0):
		return False  # 0 and 1 are never a run's group (kernel threads report pgrp 0), nor this process's own group
	leader = startTimeOf(pgid)
	if leader is not None and leader != start:
		return False  # the pid names another process now: not the recorded group
	if not groupMembers(pgid):
		return False
	try:
		os.killpg(pgid, signal.SIGKILL)
	except ProcessLookupError:
		return False
	return True


def controlPath(runDir):
	return os.path.join(runDir, config.driverValue("driver_control_file_name"))


def groupsPath(runDir):
	return os.path.join(runDir, config.driverValue("driver_groups_file_name"))


def writeJson(path, data):
	"""Writes data as one JSON object, atomically: a temporary file in the same directory, then os.replace."""
	os.makedirs(os.path.dirname(path), exist_ok=True)
	temp = f"{path}.{os.getpid()}.tmp"
	with open(temp, "w", encoding="utf-8") as handle:
		json.dump(data, handle, sort_keys=True)
		handle.write("\n")
	os.replace(temp, path)


def readJson(path):
	"""The JSON object at path, or None when the file does not exist."""
	try:
		with open(path, encoding="utf-8") as handle:
			return json.load(handle)
	except FileNotFoundError:
		return None


def appendLine(path, record):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "a", encoding="utf-8") as handle:
		handle.write(json.dumps(record, sort_keys=True) + "\n")


def readGroups(runDir):
	"""The recorded process groups of the run ({"pgid", "start"} each); a malformed line is skipped."""
	path = groupsPath(runDir)
	if not os.path.isfile(path):
		return []
	groups = []
	with open(path, encoding="utf-8") as handle:
		for line in handle:
			try:
				groups.append(json.loads(line))
			except ValueError:
				continue
	return groups


def recordRunStart(runDir, run, topic, worktree, logPath):
	"""The run process's control record: its pid, its start time, the topic, the worktree and the log. When the process leads its
	own process group (a background run), the group is recorded too: the gate processes it starts share that group."""
	pid = os.getpid()
	start = startTimeOf(pid)
	with groupLock(runDir, fcntl.LOCK_EX):
		writeJson(controlPath(runDir), {"run": run, "topic": topic, "worktree": worktree, "log": logPath, "pid": pid,
			"start": start, "stopped": None})
		if os.getpgid(0) == pid:
			appendLine(groupsPath(runDir), {"pgid": pid, "start": start})


@contextlib.contextmanager
def groupLock(runDir, mode):
	"""Open separately on every call so flock also orders threads in one driver."""
	os.makedirs(runDir, exist_ok=True)
	with open(groupsPath(runDir), "a", encoding="utf-8") as ledger:
		if mode == fcntl.LOCK_EX:
			grace = config.driverValue("driver_stop_grace_seconds")
			if not waitUntil(lambda: tryExclusive(ledger), grace, config.driverValue("driver_stop_poll_seconds")):
				raise TimeoutError("process registration still in progress; retry after registration finishes")
		else:
			fcntl.flock(ledger, mode)
		yield


def tryExclusive(ledger):
	try:
		fcntl.flock(ledger, fcntl.LOCK_EX | fcntl.LOCK_NB)
		return True
	except BlockingIOError:
		return False


@contextlib.contextmanager
def startingGroup(runDir):
	with groupLock(runDir, fcntl.LOCK_SH):
		control = readJson(controlPath(runDir)) or {}
		if control and (control.get("stopping") or control.get("stopped") or control.get("pid") != os.getpid()
				or not isRunning(control)):
			raise InterruptedError("run is stopping or has been replaced")
		yield


def groupRecorder(runDir):
	"""The adapter holds a shared lock from before spawn through the flushed record."""
	def record(pid):
		appendLine(groupsPath(runDir), {"pgid": pid, "start": startTimeOf(pid)})

	record.starting = lambda: startingGroup(runDir)
	return record


def waitUntil(condition, seconds, pollSeconds):
	deadline = time.monotonic() + seconds
	while time.monotonic() < deadline:
		if condition():
			return True
		time.sleep(pollSeconds)
	return condition()


def isStoppable(control):
	"""True when the control record names a live run process other than this one: stop never signals its own process."""
	return isRunning(control) and control["pid"] != os.getpid()


def signalRun(control, sig):
	"""Sends sig to the run process, only while it is still a stoppable process the control record names."""
	if isStoppable(control):
		try:
			os.kill(control["pid"], sig)
		except ProcessLookupError:
			pass  # it ended between the check and the signal


def stopRun(runDir):
	"""Ends the run. SIGTERM to the run process: its interrupt path kills its role process groups. After the grace period the run
	process is SIGKILLed when it still runs. Then each recorded process group that still has members is SIGKILLed (the role groups,
	and the run's own group with its gate processes). Returns {"run_pid", "forced", "groups"}: run_pid is the process signalled
	(None when none ran), forced is True when SIGKILL was needed, groups the group ids killed. The control record's "stopped" is
	set only when a run process was signalled: a stop of a run that is not running (ended, waiting, never started) leaves it."""
	grace = config.driverValue("driver_stop_grace_seconds")
	poll = config.driverValue("driver_stop_poll_seconds")
	summary = {"run_pid": None, "forced": False, "groups": []}
	# Finish in-flight registrations before signalling the driver. Never
	# hold this lock while waiting for the driver to finish shutting down.
	with groupLock(runDir, fcntl.LOCK_EX):
		control = readJson(controlPath(runDir)) or {}
		if isStoppable(control):
			summary["run_pid"] = control["pid"]
			control["stopping"] = True
			writeJson(controlPath(runDir), control)
			signalRun(control, signal.SIGTERM)
	if summary["run_pid"] is not None:
		if not waitUntil(lambda: not isStoppable(control), grace, poll):
			summary["forced"] = True
			signalRun(control, signal.SIGKILL)
			waitUntil(lambda: not isStoppable(control), grace, poll)
	with groupLock(runDir, fcntl.LOCK_EX):
		if (readJson(controlPath(runDir)) or {}) != control:
			return summary  # A new owner has already resumed the run.
		for group in readGroups(runDir):
			if killGroupIfOurs(group["pgid"], group.get("start")):
				summary["groups"].append(group["pgid"])
		if summary["run_pid"] is not None:
			control.pop("stopping", None)
			control["stopped"] = time.time()
			writeJson(controlPath(runDir), control)
	return summary
