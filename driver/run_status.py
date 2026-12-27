"""The run status file of a minor-fix run: one JSON object under the run's state directory (driver_state_dir/<run>/status.json).

The graph run rewrites it atomically at each node start and end, and at its stop, interrupt, end or error. status and stop read
it instead of the checkpoint database, so they load no graph library (langgraph, langchain_core, langsmith).

The file holds the graph's facts only: the thread, the topic, the unfinished nodes (next), the node in progress (node), the event
that wrote it, and the counters and outcome. Whether the run process is alive is never stored: the reader checks the control
record (run_control.isRunning), so a dead process is never reported as running. last_events and the merge queue's standing are
read from their own files at status time.
"""

import contextvars
import json
import os
import re

from driver import config, merge_queue, run_control

CHILD_PROGRESS = contextvars.ContextVar("child_progress", default=None)
WAITING_NODES = ("needs_decision", "pr_wait")  # the graph's interrupt nodes a person answers


class StatusError(Exception):
	"""A status file that can't be read as this version's run status (another version, or not an object)."""


def validateRunId(run):
	pattern = config.driverValue("driver_run_id_pattern")
	if not isinstance(run, str) or re.fullmatch(pattern, run) is None:
		raise ValueError(f"run id {run!r} does not match {pattern}")
	return run


def statusPath(runDir):
	return os.path.join(runDir, config.driverValue("driver_status_file_name"))


class RunActivity:
	"""Count observed activity independently of routing budgets across consecutive runs of one worktree."""
	def __init__(self, run, path):
		self.run = run
		self.path = path
		self.offset = 0
		self.active = False
		self.count = 0
		self.planning = 0
		self.implementation = 0
		self.awaitingPlanner = False
		self.nodeStart = config.driverValue("driver_progress_node_start_event")
		self.graph = config.driverValue("driver_progress_graph_role")
		self.start = config.driverValue("driver_progress_session_start_event")

	def update(self, document):
		if not self.path:
			return
		try:
			with open(self.path, "rb") as stream:
				stream.seek(self.offset)
				for line in stream:
					if not line.endswith(b"\n"):
						break
					self.consume(line)
					self.offset += len(line)
		except OSError:
			return
		self.apply(document)

	def apply(self, document):
		if self.active:
			document.update(judge_calls=self.count, planning_rounds=self.planning, implementation_rounds=self.implementation)

	def consume(self, line):
		try:
			record = json.loads(line)
		except ValueError:
			return
		if isinstance(record, dict):
			self.observe(record)

	def observe(self, record):
		if record.get("role") == self.graph:
			self.active = record.get("run") == self.run
			self.awaitingPlanner = self.active and record.get("event") == self.nodeStart and record.get("node") == "spec_planner"
			if self.active and record.get("event") == self.nodeStart and record.get("node") == "implementation":
				self.implementation += 1
		elif self.active and record.get("event") == self.start:
			self.observeRole(record.get("role"))

	def observeRole(self, role):
		if role == "flow-judge":
			self.count += 1
		if role == "spec-planner" and self.awaitingPlanner:
			self.planning += 1
			self.awaitingPlanner = False


def snapshotDocument(run, values, nextNodes, node, event):
	"""The file's object for the graph's state. values: the checkpoint's state values ({} before the first node); nextNodes: the
	unfinished nodes; node: the node in progress, or None; event: what wrote the file."""
	return {
		"version": config.driverValue("driver_status_version"),
		"thread": run,
		"topic": values.get("topic") or "",
		"event": event,
		"node": node,
		"next": list(nextNodes),
		"started": bool(values),
		"cwd": values.get("cwd"),
		"rounds": values.get("failed_rounds", 0),
		"judge_calls": sum(values.get(key, 0) for key in ("judge_calls", "route_judge_calls", "verify_judge_calls")),
		"outcome": values.get("outcome") or None,
		"message": values.get("message") or None,
	}


def writeFile(runDir, document):
	"""Writes the document atomically (a temporary file next to it, then os.replace)."""
	run_control.writeJson(statusPath(runDir), document)


def readFile(runDir):
	"""The run's status object, or None when the run has no status file. StatusError for another version."""
	path = statusPath(runDir)
	document = run_control.readJson(path)
	if document is None:
		return None
	version = config.driverValue("driver_status_version")
	found = document.get("version") if isinstance(document, dict) else None
	if found != version:
		raise StatusError(f"run status file {path} has version {found!r}, this driver reads version {version}")
	return document


def stateOf(running, nextNodes, started):
	"""running; waiting (at an interrupt node); stopped (an unfinished node: a stop, or a run killed before its node finished;
	resume continues it); ended; not-started. A run that is not running keeps the state its unfinished nodes give."""
	if running:
		return "running"
	if set(nextNodes) & set(WAITING_NODES):
		return "waiting"
	if nextNodes:
		return "stopped"
	return "ended" if started else "not-started"


def statusDocument(document, worktree, topic, control, records, standing=None, startedAt=None):
	"""The run's state as the one JSON object status --json prints: thread, topic, worktree, state, running, waiting_for (the
	interrupt kind of a wait, or the merge-turn kind of a running run queued behind the head), node, rounds, judge_calls, outcome,
	message, answers (what each answer to the stop does, one text each; only at a stop a new enough driver wrote), gate_warnings
	(gate -> what its newest run did not check; only when there is one), environment (the stop of the environment tests: status,
	numbered cases, files, HEAD, open calls, the commands for it and last_attempt, why the last run wrote no record), last_events (the newest progress records), queue (standing: {position, length} of a queued run, 1 is the head; None
	when not queued), merge_held (the stop is a held merge the person approves) and started_at (the run's first graph record's time,
	None when not known) and version."""
	waiting = document["next"]
	running = run_control.isRunning(control)
	waitKinds = config.driverValue("driver_minor_fix_wait_kinds")
	waitingFor = next((waitKinds[node] for node in waiting if node in waitKinds), None)
	if running and standing is not None and standing["position"] != merge_queue.HEAD:
		waitingFor = config.driverValue("driver_merge_queue_wait_kind")
	return {
		"version": document["version"],
		"thread": document["thread"],
		"topic": topic,
		"worktree": worktree,
		"state": stateOf(running, waiting, document["started"]),
		"running": running,
		"waiting_for": waitingFor,
		"node": document["node"] if running else (waiting[0] if waiting else None),
		**{key: document[key] for key in ("planning_rounds", "implementation_rounds", "repairs", "answers", "gate_warnings", "environment")
			if document.get(key) is not None},
		"rounds": document["rounds"],
		"judge_calls": document["judge_calls"],
		"outcome": document["outcome"],
		"message": document["message"],
		"last_events": records[-config.driverValue("driver_status_last_events_count"):],
		"queue": standing,
		"merge_held": bool(document.get("merge_held")),
		"started_at": startedAt,
	}


def textLines(document):
	"""The plain-text status of a run (status without --json, and the end of a run)."""
	waiting = document["next"]
	if any(node in WAITING_NODES for node in waiting):
		position = f"waiting at: {', '.join(waiting)}"
	elif waiting:
		position = f"stopped before: {', '.join(waiting)} (resume continues it)"
	else:
		position = "waiting at: nothing (the run ended)"
	lines = [
		f"run: {document['thread']}",
		f"worktree: {document['cwd']}",
		f"outcome: {document['outcome'] or 'none yet'}",
		f"failed rounds: {document['rounds']}",
		f"flow judge calls: {document['judge_calls']}",
		position,
	]
	lines += [f"not checked: {name}: {text}" for name, text in sorted((document.get("gate_warnings") or {}).items())]
	if "needs_decision" in waiting:
		lines += decisionLines(document)
	if "pr_wait" in waiting:
		lines.append(f"answer with: python3 -m driver.minor_fix_run answer --topic {document['topic']} --decision merged "
			"(from the main checkout, once the PR is merged)")
	return lines


def decisionLines(document):
	"""The stop at needs_decision: its reason and what the person can answer."""
	lines = [f"stop reason: {document['message'] or 'none recorded'}"]
	environment = document.get("environment") or {}
	if environment.get("last_attempt"):
		lines.append(f"last environment run: {environment['last_attempt']['error']}")
	if environment:
		lines += ["environment tests, typed in the main checkout:", *(f"  {command}" for command in environment["commands"])]
	return [*lines, "answers:", *document.get("answers", [config.driverValue("driver_decision_unrecorded_text")]),
		f"answer with: python3 -m driver.minor_fix_run answer --topic {document['topic']} --decision TEXT (from the main checkout)"]
