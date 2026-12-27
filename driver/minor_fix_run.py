"""The worktree life from the command line: the selected topic graph bound to the production role runner, the real
coverage scanner, the CRAP judge and the git runners. One topic's life, from its worktree's creation to its finish, is one
run (one LangGraph thread).

usage: python3 -m driver.minor_fix_run start --main DIR --topic TOPIC [--branch TYPE/SCOPE/TOPIC] [--plan PATH] [--target BRANCH] [--background]
       python3 -m driver.minor_fix_run answer (--worktree DIR | --topic TOPIC) --decision TEXT [--background]
       python3 -m driver.minor_fix_run merge --topic TOPIC [--background]
       python3 -m driver.minor_fix_run environment-approve --topic TOPIC [--mode MODE [--cases N,...]] --reason TEXT [--background]
       python3 -m driver.minor_fix_run environment-test --topic TOPIC [--background]
       python3 -m driver.minor_fix_run resume (--worktree DIR | --topic TOPIC) [--background]
       python3 -m driver.minor_fix_run status (--worktree DIR | --topic TOPIC) [--json]
       python3 -m driver.minor_fix_run stop (--worktree DIR | --topic TOPIC)

The thread id is the topic plus a nonce kept in <common git dir>/<driver_thread_marker_dir_name>/<topic>. start writes the
nonce, before the worktree exists, and only when the topic has no open run: a start while the topic's run has not ended is
refused (answer or status it instead); a start after the run ended (the worktree finished and removed) writes a new nonce,
so a recreated topic gets a new thread and never resumes the old one. Answer and status find the thread through the same
marker, so they still work after the worktree is gone.

start: runs from the main checkout (a worktree is refused). The branch (--branch, or when not given the plan's Branch line,
driver/plan_branch.py) must match driver_create_worktree_branch_pattern and end with the topic; the plan (--plan, default
<main>/plans/topics/<topic>.md) must be that file; the worktree path (the parent of the main checkout's
driver_create_worktree_dir_name/<topic>) must not exist. It takes the run lock, then runs the graph (create the worktree, copy
the plan, and so on) until it ends or stops at a needs-decision or a pr-merged wait.
answer: resumes the run waiting at needs-decision or pr-merged with TEXT as the person's decision (same thread, same checkpoints).
At needs-decision the run returns to the step it stopped at (minor_fix.STOP_RETURN): a role's step gets TEXT in its prompt, a script
step reruns without it, and the counters over their bounds are reset (every stop that comes again asks again).
A stop caused by a gate error takes only these answers (decisions.py); status lists them, any other is refused and the run waits on:
  retry               the stopped gates run again on the files as they are now; no role runs
  repair qa [note]    qa repairs the tests with the stop's reason and the note, then every gate after it runs again
  repair dev [note]   the developer repairs the implementation the same way
  repair worker [note]  a hot fix has one worker for tests and implementation: it takes this in place of the two above
merge: the person's approval of a run stopped for review (a held merge: local_merge HELD, the person-review hold alone). It lifts
that hold for the run's merge; every other merge check still runs, the run queues again for the local merge, then merges and
finishes. Refused when the run is not stopped for review.
environment-approve: the person's approval of the marked tests a stop lists (environment_node.py), each case red-green unless --mode
names another for it (--cases: the numbers of the list; without them all). Refused when the run waits at no such stop, or the tests
changed since the list was shown. No role can run it: the state directory is outside every role's sandbox.
environment-test: the person's start of the approved tests for the HEAD the stop names (environment_run.py): both sides run in their
sandbox, the records are written, and the run goes on at the merge of its target. Refused when the run does not wait for it, the
worktree is not clean, or HEAD is not the one shown and checked. A run that is cut or has no environment leaves no record and the
stop as it was; status says why.
resume: continues a stopped or killed run of the same thread from its checkpoint, at the node that did not finish (the finished
nodes are not run again). Refused when the run is running, waiting at an interrupt (answer it), ended, or never started, and
while a process group the run recorded still has live members (a killed run's role processes): stop the run first, stop kills them.
--background (start, answer, resume): the run is detached (its own session) and the command returns at once with the topic, the log
and the progress file; the run's stdout and stderr go to driver_state_dir/<background log dir>/<topic>.log, unbuffered.
status: prints the run state from its status file (run_status.py, written by the run at each node start and end and at its stop,
interrupt, end or error); --json prints it as one JSON object (version, state, running, waiting_for, node, ...). status and stop load
no graph library.
stop: ends a running run: SIGTERM to the run process (its interrupt path kills its role process groups), SIGKILL after the grace
period, then SIGKILL to the recorded process groups that still have members (run_control.stopRun). A run that is not running
keeps its state: an ended run stays ended, a run waiting at an interrupt keeps its wait (answer it), a never-started run stays so.
Every graph node's start and end, and the stop, are appended as JSON lines to the worktree's progress file (adapter.progressPath).
Checkpoints, evidence, control records and the status file live under driver_state_dir, never in a worktree. Exit codes: driver_minor_fix_cli_exit_codes.

A run that finished successfully (the graph reached its end, the worktree was removed, the todo record was written and the cost
was recorded: finishedOk) has its own data deleted after its state is printed: its checkpoint thread, its run directory, its
background log, its progress file, its thread marker and its run lock. Every other end keeps its data. A failed deletion is
printed as "run data not fully deleted" and never changes the result. After the deletion the topic has no run (status, answer,
resume and stop refuse with "has no run"), and a start makes a new life.
"""

import argparse
import datetime
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

# The graph library (langgraph, and the modules that import it) is imported only inside the commands that run the graph, so
# status and stop load none of it: they read the run status file (run_status) and the progress file.
from driver import (adapter, config, coverage_gate, crap_gate, execution_report, finish_worktree_node, git, merge_queue, plan_branch, run_control,
	run_status, todo_node, topic_language, topic_tmp)
from driver.budgets import fromConversation, roleBudgets, validateSnapshot
from driver.run_status import WAITING_NODES, validateRunId

BACKGROUND_FLAG = "--background"


class Refused(Exception):
	"""A start, answer, status or stop the rules forbid. The message is the refusal's text."""


def exitCode(name):
	return config.exitCodeMap("driver_minor_fix_cli_exit_codes")[name]


def stateDir():
	return os.path.expanduser(config.driverValue("driver_state_dir"))


def runDirOf(run):
	"""The run's own directory under driver_state_dir: its control record, its groups and its evidence."""
	return os.path.join(stateDir(), run)


def logPathOf(topic):
	return os.path.join(stateDir(), config.driverValue("driver_background_log_dir_name"), f"{topic}.log")


def planPath(topic):
	"""The topic's plan file, relative to the worktree (the state keys plan and test_plan)."""
	return os.path.join(config.driverValue("driver_create_worktree_plan_dir"), f"{topic}.md")


def runEvidence(run):
	"""The evidence directory of a run: under driver_state_dir, created on use."""
	evidence = os.path.join(runDirOf(run), config.driverValue("driver_run_evidence_dir_name"))
	os.makedirs(evidence, exist_ok=True)
	return evidence


def databasePath():
	return os.path.join(stateDir(), config.driverValue("driver_state_db_file_name"))


def checkRun(run):
	try:
		return validateRunId(run)
	except ValueError as error:
		raise Refused(str(error)) from error


def checkTopic(topic):
	pattern = config.driverValue("driver_topic_allowed_pattern")
	if not isinstance(topic, str) or re.fullmatch(pattern, topic) is None:
		raise Refused(f"topic {topic!r} does not match driver_topic_allowed_pattern")
	return topic


def requireMainCheckout(cwd):
	"""The common git dir of the main checkout at cwd; a worktree (or no repository) is refused."""
	try:
		gitDir, commonDir = git.gitDirs(cwd)
	except git.GitError as error:
		raise Refused(f"{cwd} is not a git checkout: {error}") from error
	if gitDir != commonDir:
		raise Refused(f"{cwd} is a worktree: a topic's life starts from the main checkout")
	return commonDir


def worktreePathOf(mainDir, topic):
	"""The path create_worktree makes for the topic (the node's own expected path)."""
	parent = os.path.dirname(os.path.realpath(mainDir))
	return os.path.realpath(os.path.join(parent, config.driverValue("driver_create_worktree_dir_name"), topic))


def checkStart(mainDir, topic, branch, plan):
	"""Refuses a start the rules forbid before anything is written; returns the worktree path it will create."""
	branchPattern = config.driverValue("driver_create_worktree_branch_pattern")
	if re.fullmatch(branchPattern, branch) is None:
		raise Refused(f"branch {branch!r} does not match {branchPattern}")
	if branch.rsplit("/", 1)[-1] != topic:
		raise Refused(config.driverValue("driver_branch_topic_reason"))
	expected = os.path.realpath(plan_branch.planFileOf(mainDir, topic))
	if os.path.realpath(plan) != expected or not os.path.isfile(expected):
		raise Refused(f"{config.driverValue('driver_plan_source_reason')}: {expected}")
	worktree = worktreePathOf(mainDir, topic)
	if os.path.lexists(worktree):
		raise Refused(f"{config.driverValue('driver_worktree_exists_reason')}: {worktree}")
	return worktree


def startInputs(args, mainDir, topic):
	"""Fills args.plan (default <main>/plans/topics/<topic>.md) and, when --branch is not given, args.branch from the plan's Branch
	line. The refusal names what is missing, repeated, malformed or for another topic."""
	args.plan = os.path.realpath(args.plan) if args.plan is not None else os.path.realpath(plan_branch.planFileOf(mainDir, topic))
	if args.branch is None:
		try:
			args.branch = plan_branch.branchInFile(args.plan, topic)
		except plan_branch.PlanBranchError as error:
			raise Refused(str(error)) from error


def markerPath(commonDir, topic):
	return os.path.join(commonDir, config.driverValue("driver_thread_marker_dir_name"), topic)


def readNonce(commonDir, topic):
	"""The nonce of the topic's last life, or None when the topic has never started."""
	try:
		with open(markerPath(commonDir, topic), encoding="utf-8") as handle:
			return handle.read().strip() or None
	except FileNotFoundError:
		return None


def writeNonce(commonDir, topic, nonce=None):
	"""A new nonce for the topic's new life (a new thread)."""
	nonce = nonce or secrets.token_hex(8)
	path = markerPath(commonDir, topic)
	os.makedirs(os.path.dirname(path), exist_ok=True)
	temp = f"{path}.{os.getpid()}.tmp"
	with open(temp, "w", encoding="utf-8") as handle:
		handle.write(nonce + "\n")
	os.replace(temp, path)
	return nonce


def runOfTopic(commonDir, topic):
	"""The run (thread) id of the topic's last life, or None when the topic has never started."""
	nonce = readNonce(commonDir, topic)
	return None if nonce is None else checkRun(f"{topic}-{nonce}")


def mainRootOf(commonDir):
	return os.path.dirname(commonDir)


def lockPathOf(commonDir, worktree):
	"""The run lock file of a worktree life, keyed by the worktree's resolved path (start, answer and resume name it the same way)."""
	digest = hashlib.sha256(os.path.realpath(worktree).encode("utf-8")).hexdigest()
	return os.path.join(commonDir, config.driverValue("driver_run_lock_dir_name"), f"{digest}.lock")


@contextlib.contextmanager
def runLock(commonDir, worktree):
	"""An exclusive, non-blocking lock held for the whole start or answer of the topic's life (the flock style of
	nodes.worktreeLock, its own file under driver_run_lock_dir_name, keyed by the worktree path, which start knows before the
	worktree exists): a second start or answer is refused, other topics take their own locks and run in parallel."""
	path = lockPathOf(commonDir, worktree)
	os.makedirs(os.path.dirname(path), exist_ok=True)
	handle = open(path, "a+", encoding="utf-8")
	try:
		fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
	except BlockingIOError as error:
		handle.close()
		raise Refused(f"worktree {worktree} has a run in progress: another start or answer holds its run lock") from error
	try:
		yield
	finally:
		fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
		handle.close()


def requireUnlocked(worktree):
	"""Refuses a worktree whose driver lock a role process holds (checked and released at once: the graph's own lock per role)."""
	from driver import nodes  # the graph library: only the commands that run the graph reach this

	try:
		with nodes.worktreeLock(worktree):
			pass
	except nodes.RunLocked as error:
		raise Refused(str(error)) from error


def lifeOf(args):
	"""(common git dir, topic, worktree path) of --worktree (its branch's topic) or --topic (the repository at the current
	directory). The worktree path need not exist any more (a finished topic)."""
	if args.worktree is not None:
		cwd = os.path.realpath(args.worktree)
		try:
			git.trustByLayout(cwd)
			commonDir = git.gitDirs(cwd)[1]
		except git.GitError as error:
			raise Refused(f"{cwd} is not a git checkout: {error}") from error
		try:
			topic = topic_tmp.topicOf(cwd)
		except topic_tmp.TopicError as error:
			raise Refused(f"{cwd} is not a topic worktree: {error}") from error
		return commonDir, topic, cwd
	try:
		commonDir = git.gitDirs(os.getcwd())[1]
	except git.GitError as error:
		raise Refused(f"the current directory is not a git checkout: {error}") from error
	topic = checkTopic(args.topic)
	return commonDir, topic, worktreePathOf(mainRootOf(commonDir), topic)


def runnerFor():
	"""The production role runner (the Claude CLI with native sandbox settings); the tests replace this factory, never a role."""
	return adapter.productionRunner()


def lifeRunnersFor(mainDir):
	"""The worktree life's runners and modes (minor_fix.buildMinorFix's keyword arguments). Empty in production: the defaults
	apply (the real scripts, git, and the flow-mode reader). The tests replace this factory."""
	return {}


PLANNED_FIX_KIND = "planned-fix"
HOT_FIX_KIND = "hot-fix"
MINOR_FIX_KIND = "minor-fix"
FEATURE_FLOW_KIND = "feature-flow"


def graphKindOf(branch):
	"""The graph a branch's run runs, by its type (driver_graph_kind_by_branch_type): fix/, plannedfix/ or hotfix/ for repairs, feature/ the
	feature-flow parent. A branch type with no graph is refused."""
	kind = config.driverValue("driver_graph_kind_by_branch_type").get(branch.split("/", 1)[0])
	if kind is None:
		raise Refused(f"{config.driverValue('driver_graph_kind_unknown_reason')}: {branch}")
	return kind


PLANNED_PARENT_VERSION = "planned-fix-v3"
HOT_PARENT_VERSION = "hot-fix-v3"
FEATURE_PARENT_VERSION = "feature-flow-v5"
MINOR_PARENT_VERSION = "minor-fix-v5"
# the parents without environment_gate: every node they have is still there, and their budgets are the current role set
PRE_ENVIRONMENT = {"planned-fix-v2": PLANNED_FIX_KIND, "hot-fix-v2": HOT_FIX_KIND,
	"feature-flow-v4": FEATURE_FLOW_KIND, "minor-fix-v4": MINOR_FIX_KIND}
PRE_EPIC = {"planned-fix-v1": PLANNED_FIX_KIND, "hot-fix-v1": HOT_FIX_KIND,
	"feature-flow-v3": FEATURE_FLOW_KIND, "minor-fix-v3": MINOR_FIX_KIND}
PRE_WORKER = {"feature-flow-v2": FEATURE_FLOW_KIND, "minor-fix-v2": MINOR_FIX_KIND}


def graphVersion(runDir):
	path = os.path.join(runDir, config.driverValue("driver_graph_kind_file_name"))
	try:
		with open(path, encoding="utf-8") as handle:
			return handle.read().strip()
	except FileNotFoundError:
		return ""


def runGraphKind(runDir):
	"""The v2 parents have the same node names but predate the hot fix budget slot."""
	kind = graphVersion(runDir)
	if kind in PRE_ENVIRONMENT:
		return PRE_ENVIRONMENT[kind]
	if kind in PRE_EPIC:
		return PRE_EPIC[kind]
	if kind in PRE_WORKER:
		return PRE_WORKER[kind]
	if kind == PLANNED_PARENT_VERSION:
		return PLANNED_FIX_KIND
	if kind == HOT_PARENT_VERSION:
		return HOT_FIX_KIND
	if kind == FEATURE_PARENT_VERSION:
		return FEATURE_FLOW_KIND
	if kind == MINOR_PARENT_VERSION:
		return MINOR_FIX_KIND
	raise Refused(f"Checkpoint {kind or 'without a version'} uses an older graph or unknown version. "
		"Resume it with the driver that started it.")


def writeRunGraphKind(runDir, kind):
	with open(os.path.join(runDir, config.driverValue("driver_graph_kind_file_name")), "w", encoding="utf-8") as handle:
		versions = {PLANNED_FIX_KIND: PLANNED_PARENT_VERSION, HOT_FIX_KIND: HOT_PARENT_VERSION, FEATURE_FLOW_KIND: FEATURE_PARENT_VERSION, MINOR_FIX_KIND: MINOR_PARENT_VERSION}
		handle.write(versions[kind] + "\n")


def budgetsOf(mainDir, topic):
	"""The topic's conversation budgets as roleBudgets overrides: the "budgets" object of its worker plan (driver_worker_plan_dir
	in the main checkout), {} when there is no plan or it names none. Refused, with the reason, when the object is not valid."""
	path = os.path.join(mainDir, config.driverValue("driver_worker_plan_dir"), f"{topic}.json")
	if not os.path.isfile(path):
		return {}
	try:
		with open(path, encoding="utf-8") as handle:
			document = json.load(handle)
	except ValueError as error:
		raise Refused(f"{path} is not valid JSON: {error}") from error
	if not isinstance(document, dict):
		raise Refused(f"{path} must be a JSON object")
	if "budgets" not in document:
		return {}
	try:
		return fromConversation(document["budgets"])
	except config.ConfigError as error:
		raise Refused(f"{path}: {error}") from error


ROLE_BUDGETS_FILE = "role-budgets.json"


def writeBudgetSnapshot(runDir, conversation):
	"""Resolve and persist every role's effective limit for a new run."""
	resolved = roleBudgets(conversation)
	run_control.writeJson(os.path.join(runDir, ROLE_BUDGETS_FILE), resolved)
	return resolved


def snapshotForRun(run, snapshot):
	"""Validate the exact role set recorded by the graph that started the run."""
	version = graphVersion(runDirOf(run))
	return validateSnapshot(snapshot, beforeHotFix=version in PRE_WORKER, beforeEpic=version in PRE_EPIC or version in PRE_WORKER)


def runBudgets(run, mainDir, topic):
	"""Read a run's immutable budget snapshot; pre-snapshot runs retain their former config/plan behavior."""
	path = os.path.join(runDirOf(run), ROLE_BUDGETS_FILE)
	try:
		with open(path, encoding="utf-8") as handle:
			return snapshotForRun(run, json.load(handle))
	except FileNotFoundError:
		return roleBudgets(budgetsOf(mainDir, topic))
	except (ValueError, config.ConfigError) as error:
		raise Refused(f"{path}: invalid role budget snapshot: {error}") from error


def verifyRunBudgets(run, budgets, checkpointValues):
	"""Refuse a continuation when its checkpoint and durable snapshot disagree, or a snapshot is missing."""
	path = os.path.join(runDirOf(run), ROLE_BUDGETS_FILE)
	hasCheckpointBudgets = "role_budgets" in checkpointValues
	checkpointBudgets = checkpointValues.get("role_budgets")
	if not os.path.isfile(path):
		if hasCheckpointBudgets:
			raise Refused(f"{path} is missing for a run with snapshotted checkpoint budgets")
		return
	try:
		checkpointBudgets = snapshotForRun(run, checkpointBudgets)
	except config.ConfigError as error:
		raise Refused(f"{path}: invalid checkpoint role budgets: {error}") from error
	if checkpointBudgets != budgets:
		raise Refused(f"{path} disagrees with the run checkpoint budgets")


def graphBuilder(kind):
	if kind not in (FEATURE_FLOW_KIND, MINOR_FIX_KIND, HOT_FIX_KIND, PLANNED_FIX_KIND):
		raise Refused(f"{config.driverValue('driver_graph_kind_unknown_reason')}: {kind}")
	from driver import feature_flow, hot_fix, minor_fix  # the graph library: only the commands that run the graph reach this

	return {FEATURE_FLOW_KIND: feature_flow.buildFeatureFlow, MINOR_FIX_KIND: minor_fix.buildMinorFix,
		HOT_FIX_KIND: hot_fix.buildHotFix, PLANNED_FIX_KIND: minor_fix.buildPlannedFix}[kind]


def compileGraph(saver, evidenceDir, judge, mainDir, kind=MINOR_FIX_KIND, budgets=None):
	"""The graph of a run's kind: the selected topic parent compiled with the same factories and runners.
	budgets: the topic's conversation overrides (budgetsOf), passed to the graph's role budgets."""
	build = graphBuilder(kind)
	language = config.driverValue("driver_minor_fix_coverage_language")
	if language not in config.loadJson("home.json")["toolchains"]["languages"]:
		raise config.ConfigError(f"driver_minor_fix_coverage_language {language!r} is not a toolchains.languages name")
	return build(adapter=runnerFor(), evidenceDir=evidenceDir, checkpointer=saver,
		coverageScanner=coverageScannerFor(evidenceDir), crapJudge=judge, budgets=budgets, **lifeRunnersFor(mainDir))


def coverageScannerFor(evidenceDir):
	"""The coverage gate in the language the repository chooses (topic_language.py)."""
	report = os.path.join(evidenceDir, config.driverValue("driver_minor_fix_coverage_file_name"))
	return topic_language.scanningIn(lambda cwd, language: coverage_gate.scanChanges(cwd, language, report), coverage_gate.errorResult)


def crapJudgeFor(mainDir):
	"""The CRAP judge with the limits of the repo (its quality file at the base commit, over home.json)."""
	ccnMax, crapMax, markerMax = crap_gate.limitsOf(mainDir)
	return lambda facts, coverage, missing, derivesTargets, commandHint: crap_gate.judgeCrap(
		facts, coverage, ccnMax, crapMax, markerMax, missing, derivesTargets, commandHint)


def statusOnlyJudge(*args):
	raise RuntimeError("the status command never judges a result")


def threadOf(run):
	return {"configurable": {"thread_id": run}}


def runOpen(saver, run, mainDir, budgets=None):
	"""True when the run exists and has not ended (a waiting node is next)."""
	graph = compileGraph(saver, runEvidence(run), statusOnlyJudge, mainDir, kind=runGraphKind(runDirOf(run)), budgets=budgets)
	snapshot = graph.get_state(threadOf(run))
	verifyRunBudgets(run, budgets, snapshot.values)
	return bool(snapshot.values) and bool(snapshot.next)


def progressSink(commonDir, worktree):
	"""The worktree's progress file (the role records of adapter.ProgressRecorder and the graph's records)."""
	return adapter.JsonLinesSink(adapter.progressPathIn(commonDir, worktree))


def emit(sink, run, event, **fields):
	"""One graph record in the progress file. A write that fails is dropped: the record serves the panes, and the run goes on."""
	record = {"role": config.driverValue("driver_progress_graph_role"), "run": run, "event": event, "ts": time.time(), **fields}
	try:
		sink.write(record)
	except OSError:
		pass


def errorText(error):
	return None if not error else f"{type(error).__name__}: {error}"


def addEpicStatus(document, snapshot):
	if snapshot.values.get("epic"):
		document["child_run"] = snapshot.values.get("child_run")
		if snapshot.interrupts:
			document["next"] = ["needs_decision"]
			document["message"] = snapshot.interrupts[0].value["message"]


def addAnswers(document, snapshot):
	"""What the person can answer, from the interrupt itself (nodes.interruptNode), and what the gates did not check. The
	interrupt's message leads with the refusal when an answer was refused inside the graph."""
	warnings = snapshot.values.get("gate_warnings")
	if warnings:
		document["gate_warnings"] = warnings
	if "needs_decision" not in document["next"] or not snapshot.interrupts:
		return
	request = snapshot.interrupts[0].value
	if "answers" in request:
		document.update(answers=request["answers"], message=request["message"] or None)


def addEnvironment(document, snapshot):
	"""The stop of the environment tests the run waits at, for the status and the pane: what it asks, and the commands for it."""
	if "needs_decision" not in document["next"] or not snapshot.interrupts:
		return
	from driver import environment_node  # only the commands that run the graph reach this

	view = environment_node.waitingOf(snapshot.values)
	if view:
		stop = environment_node.REMOVAL if view["status"] == environment_node.APPROVE and not view["cases"] else view["status"]
		commands = config.driverValue("driver_environment_commands")[stop]
		document["environment"] = {**{key: value for key, value in view.items() if key != "requests"}, "kinds": sorted(view["requests"]),
			"commands": [command.format(topic=document["topic"]) for command in commands]}


def recordEvent(document, progressPath, task):
	try:
		task = task or {}
		timestamp = task.get("timestamp")
		if timestamp:
			timestamp = datetime.datetime.fromisoformat(timestamp).timestamp()
		taskId = (task.get("payload") or {}).get("id")
		execution_report.record(stateDir(), document, progressPath, timestamp, taskId, payload=task.get("payload"))
	except Exception as error:  # Reporting must never change a graph decision or prevent cleanup.
		print(f"warning: execution history not written: {error}", file=sys.stderr)


def statusWriter(graph, cfg, run, progressPath=None):
	"""The run's status writer: note(node, event) rewrites its status file from the graph's checkpoint (state values, unfinished
	nodes). A write that fails is reported and dropped: the run goes on, and the checkpoint keeps the state."""
	calls = run_status.RunActivity(run, progressPath)

	def note(node, event, task=None):
		historyNode = node
		if event == config.driverValue("driver_progress_node_end_event"):
			node = None
		snapshot = graph.get_state(cfg)
		waiting = list(snapshot.next)
		if event == "interrupt":
			# Status displays the interrupted child. Resume still uses the parent checkpoint.
			if waiting == ["implementation"] and node:
				waiting = [node]
			node = None
		document = run_status.snapshotDocument(run, dict(snapshot.values), waiting, node, event)
		calls.update(document)
		document["merge_held"] = mergeHeld(snapshot.values)
		addEpicStatus(document, snapshot)
		addAnswers(document, snapshot)
		addEnvironment(document, snapshot)
		try:
			run_status.writeFile(runDirOf(run), document)
		except OSError as error:
			print(f"warning: run status file not written: {error}", file=sys.stderr)

		if progressPath:
			recordEvent(dict(document, node=historyNode), progressPath, task)

	return note


def runTracked(graph, inputValue, cfg, commonDir, worktree, run):
	sink = progressSink(commonDir, worktree)
	runGraph(graph, inputValue, cfg, sink, run, statusWriter(graph, cfg, run, adapter.progressPathIn(commonDir, worktree)))


def stopEvent(error, nestedState):
	if isinstance(error, KeyboardInterrupt):
		return "interrupt"
	if nestedState is not None:
		from langgraph.errors import GraphInterrupt
		if isinstance(error, GraphInterrupt):
			nestedState["waiting_for_decision"] = True
			return "interrupt"
	return "error"


def invocationKind(value):
	if getattr(value, "resume", None) is not None:
		return "answer"
	return "resume" if value is None else "start"


def runGraph(graph, inputValue, cfg, sink, run, writeStatus=None, *, nestedState=None):
	"""Runs the graph until it stops (the end, an interrupt, or an error). Each node's start and end go to the progress file:
	LangGraph's debug stream gives both (a task, then its result), so the graph itself is unchanged. writeStatus(node, event)
	(statusWriter) rewrites the status file at the start, at each node's start and end, and at the stop, interrupt, end or error."""
	note = writeStatus or (lambda node, event, task=None: None)
	startEvent = config.driverValue("driver_progress_node_start_event")
	endEvent = config.driverValue("driver_progress_node_end_event")
	note(None, "start", {"payload": {"invocation": invocationKind(inputValue)}})
	event = "end"
	active = None

	def progress(chunk):
		nonlocal active
		kind = chunk.get("type")
		payload = chunk.get("payload") or {}
		if kind == "task":
			active = payload.get("name")
			emit(sink, run, startEvent, node=active)
			note(active, startEvent, chunk)
		elif kind == "task_result":
			emit(sink, run, endEvent, node=payload.get("name"), interrupted=bool(payload.get("interrupts")),
				error=errorText(payload.get("error")))
			active = None
			note(payload.get("name"), endEvent, chunk)

	token = run_status.CHILD_PROGRESS.set(progress)
	try:
		# Nested graphs inherit both the saver and durability. Persist the guard before its role can write.
		if nestedState is not None:
			result = inputValue
			for kind, value in graph.stream(inputValue, stream_mode=["debug", "values"]):
				if kind == "values":
					result = value
					nestedState.update(value)
				else:
					progress(value)
			return result
		for chunk in graph.stream(inputValue, cfg, stream_mode="debug", durability="sync" if graph.checkpointer else None):
			progress(chunk)
	except BaseException as error:
		event = stopEvent(error, nestedState)
		raise
	finally:
		run_status.CHILD_PROGRESS.reset(token)
		note(active if event == "interrupt" else None, event)


@contextlib.contextmanager
def recordingGroups(run):
	"""Records the process group of each role process the run starts (adapter.PROCESS_STARTED_HOOKS) for the whole run call."""
	hook = run_control.groupRecorder(runDirOf(run))
	adapter.PROCESS_STARTED_HOOKS.append(hook)
	try:
		yield
	finally:
		adapter.PROCESS_STARTED_HOOKS.remove(hook)


@contextlib.contextmanager
def interruptOnTerm():
	"""SIGTERM raises KeyboardInterrupt in the run process: the normal interrupt path, so every role process group is killed
	by the adapter's own cleanup before the run ends. The previous handler comes back afterwards."""
	def interrupt(signum, frame):
		raise KeyboardInterrupt

	previous = signal.signal(signal.SIGTERM, interrupt)
	try:
		yield
	finally:
		signal.signal(signal.SIGTERM, previous)


def finishedOk(values, nextNodes):
	"""True when the run reached its end (no node left) with the worktree removed, the todo record written and the cost recorded.
	Pure: the checkpoint's values and unfinished nodes are its inputs."""
	return (bool(values) and not nextNodes and values.get("finish_status") == finish_worktree_node.REMOVED
		and values.get("todo_status") == todo_node.WRITTEN
		and values.get("cost_status") == config.driverValue("driver_cost_recorded_status"))


def removeTree(path):
	if os.path.isdir(path):
		shutil.rmtree(path)


def removeIfExists(path):
	try:
		os.remove(path)
	except FileNotFoundError:
		pass


def deleteRunData(saver, commonDir, topic, worktree, run):
	"""Deletes a finished run's own data: its checkpoint thread (the saver's delete: this run's rows only), its run directory, its
	background log, its progress file, its thread marker and its run lock (keyed by the worktree, so one per life). Each step runs
	even when an earlier one failed. Returns the failures as "<step>: <error>" (an empty list when all went). Called by the runner
	after the graph returned, never by a node."""
	steps = [
		("checkpoint thread", lambda: saver.delete_thread(run)),
		("run directory", lambda: removeTree(runDirOf(run))),
		("background log", lambda: removeIfExists(logPathOf(topic))),
		("progress file", lambda: removeIfExists(adapter.progressPathIn(commonDir, worktree))),
		("thread marker", lambda: removeIfExists(markerPath(commonDir, topic))),
		("run lock", lambda: removeIfExists(lockPathOf(commonDir, worktree))),
	]
	failures = []
	for name, step in steps:
		try:
			step()
		except (OSError, sqlite3.Error) as error:
			failures.append(f"{name}: {error}")
	return failures


def finishUp(graph, cfg, saver, commonDir, topic, worktree, run):
	"""Prints the run's state (read from its status file, so before any deletion), then deletes a successfully finished run's data.
	A failed deletion is printed and never changes the exit code."""
	code = printRunStatus(run)
	snapshot = graph.get_state(cfg)
	if not finishedOk(dict(snapshot.values), list(snapshot.next)):
		return code
	failures = deleteRunData(saver, commonDir, topic, worktree, run)
	if failures:
		print(f"run data not fully deleted: {'; '.join(failures)}; the run's result is unchanged")
	else:
		print("run data deleted: checkpoint thread, run directory, background log, progress file, thread marker, run lock")
	return code


def readStatusOf(run):
	"""The run's status object from its status file. Refused when the run has no status file or its version is not read."""
	try:
		document = run_status.readFile(runDirOf(run))
	except run_status.StatusError as error:
		raise Refused(str(error)) from error
	if document is None:
		raise Refused(f"run {run} does not exist: no status file under {runDirOf(run)}")
	if document.get("thread") != run:
		raise Refused(f"status thread does not match run {run}")
	return document


def printRunStatus(run):
	print("\n".join(run_status.textLines(readStatusOf(run))))
	return exitCode("done")


def progressRecords(path):
	"""The records of a progress file, in order; a line that is not a JSON object is skipped. [] when there is no file."""
	if not os.path.isfile(path):
		return []
	records = []
	with open(path, encoding="utf-8") as handle:
		for line in handle:
			try:
				record = json.loads(line)
			except ValueError:
				continue
			if isinstance(record, dict):
				records.append(record)
	return records


def stateNow(run):
	"""The run's state (run_status.stateOf) from its control record and its status file, read now. A run with no status file has
	not started."""
	control = run_control.readJson(run_control.controlPath(runDirOf(run))) or {}
	try:
		document = run_status.readFile(runDirOf(run))
	except run_status.StatusError as error:
		raise Refused(str(error)) from error
	if document is None:
		return "not-started"
	return run_status.stateOf(run_control.isRunning(control), document["next"], document["started"])


def resumeRefusal(values, nextNodes, running, live, run):
	"""The reason a resume is refused, or None when the run can continue from its checkpoint (pure: the checks are its inputs)."""
	if not values:
		return f"run {run} never started: it has no checkpoint (start the topic instead)"
	if running:
		return f"run {run} is running: stop it first, then resume"
	waiting = [node for node in nextNodes if node in WAITING_NODES]
	if waiting:
		return f"run {run} is waiting at an interrupt ({waiting[0]}): answer it with answer; resume continues a stopped run"
	if not nextNodes:
		return f"run {run} ended: nothing to resume"
	if live:
		return (f"run {run} has live process groups {', '.join(str(pgid) for pgid in live)} (its killed role processes): "
			"stop the run first (stop kills them), then resume")
	return None


def liveGroups(runDir):
	"""The recorded process groups of the run that still have live members (a killed run's role processes may outlive it)."""
	live = []
	for group in run_control.readGroups(runDir):
		pgid = group.get("pgid")
		if not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgid(0):
			continue
		leader = run_control.startTimeOf(pgid)
		if leader is not None and leader != group.get("start"):
			continue  # the pid names another process now: not the recorded group
		if run_control.groupMembers(pgid):
			live.append(pgid)
	return live


def detached(argv, logPath):
	"""Starts this command line (argv: the arguments after the module name, without --background) as a detached process: its own
	session, stdout and stderr in logPath, unbuffered. The child runs the foreground command. Returns the child's pid."""
	srcDir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the directory that holds the driver package
	pythonPath = os.pathsep.join(path for path in (srcDir, os.environ.get("PYTHONPATH", "")) if path)
	env = {**os.environ, "PYTHONPATH": pythonPath, "PYTHONUNBUFFERED": "1"}
	os.makedirs(os.path.dirname(logPath), exist_ok=True)
	with open(logPath, "ab") as log:
		# nosemgrep: dangerous-subprocess-use-audit — restarts this same driver module using sys.executable and an argv list.
		process = subprocess.Popen([sys.executable, "-u", "-m", "driver.minor_fix_run", *argv], cwd=os.getcwd(), env=env,
			stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
	return process.pid


def announce(verb, topic, pid, commonDir, worktree):
	print("\n".join([
		f"{verb}: topic {topic} in the background (pid {pid})",
		f"log: {logPathOf(topic)}",
		f"progress: {adapter.progressPathIn(commonDir, worktree)}",
		f"status: python3 -m driver.minor_fix_run status --topic {topic} --json (from the main checkout)",
	]))
	return exitCode("done")


def startArgv(args):
	argv = ["start", "--main", args.main, "--topic", args.topic, "--branch", args.branch, "--plan", args.plan]
	if args.target:
		argv += ["--target", args.target]
	return argv


def mergeRefusal(values, nextNodes, run):
	"""The reason the person's merge is refused, or None: only a run waiting at a stop that is a held merge (the merge stage
	held it for review, check 5 alone) can be approved. Pure: the checkpoint's values and unfinished nodes are its inputs."""
	if "needs_decision" not in nextNodes:
		return f"run {run} is not stopped for review: it is not waiting at a stop"

	if not mergeHeld(values):
		return f"run {run} is not stopped for review: its stop is not a held merge"
	return None


def mergeHeld(values):
	"""Whether the checkpoint's values are a held merge: the local merge held the run for review (the status file's merge_held)."""
	from driver import local_merge_node, minor_fix  # the graph library: only the graph's own commands reach this

	return values.get("merge_status") == local_merge_node.HELD and values.get(minor_fix.LAST_NODE_KEY) == "local_merge"


def mergeArgv(args):
	return ["merge", "--topic", args.topic]


def stoppedForReview(commonDir, topic, run):
	"""Raises Refused unless the topic's run is stopped for review (mergeRefusal)."""
	from driver import store  # the graph library: only the commands that run the graph reach this

	with store.openCheckpointer(databasePath()) as saver:
		graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainRootOf(commonDir)), mainRootOf(commonDir),
			kind=runGraphKind(runDirOf(run)), budgets=runBudgets(run, mainRootOf(commonDir), topic))
		snapshot = graph.get_state(threadOf(run))
		verifyRunBudgets(run, runBudgets(run, mainRootOf(commonDir), topic), snapshot.values)
		reason = mergeRefusal(dict(snapshot.values), list(snapshot.next), run)
	if reason is not None:
		raise Refused(reason)


def mergeDetached(args):
	"""merge --background: the same refusals as the foreground merge, checked here, then the merge in a detached process."""
	commonDir, topic, worktree = lifeOf(args)
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
	stoppedForReview(commonDir, topic, run)
	pid = detached(mergeArgv(args), logPathOf(topic))
	return announce("merge sent", topic, pid, commonDir, worktree)


def merge(args):
	"""The person's approval of a held merge (module doc): the run resumes at its local merge with the review hold lifted."""
	if args.background:
		return mergeDetached(args)
	from langgraph.types import Command  # the graph library: only the commands that run the graph reach this

	from driver import minor_fix, store

	commonDir, topic, worktree = lifeOf(args)
	with runLock(commonDir, worktree):
		if os.path.isdir(worktree):
			requireUnlocked(worktree)
		run = runOfTopic(commonDir, topic)
		if run is None:
			raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
		stoppedForReview(commonDir, topic, run)
		with store.openCheckpointer(databasePath()) as saver:
			graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainRootOf(commonDir)), mainRootOf(commonDir),
			kind=runGraphKind(runDirOf(run)), budgets=runBudgets(run, mainRootOf(commonDir), topic))
			cfg = threadOf(run)
			run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
			with recordingGroups(run):
				runTracked(graph, Command(resume=minor_fix.REVIEW_APPROVAL), cfg, commonDir, worktree, run)
			return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)


def answerArgv(args):
	target = ["--worktree", args.worktree] if args.worktree is not None else ["--topic", args.topic]
	return ["answer", *target, f"--decision={args.decision}"]  # the = form: a decision text may start with a dash


def resumeArgv(args):
	target = ["--worktree", args.worktree] if args.worktree is not None else ["--topic", args.topic]
	return ["resume", *target]


def startDetached(args):
	"""start --background: the same refusals as the foreground start, checked here, then the run in a detached process."""
	mainDir = os.path.realpath(args.main)
	commonDir = requireMainCheckout(mainDir)
	topic = checkTopic(args.topic)
	startInputs(args, mainDir, topic)
	checkStart(mainDir, topic, args.branch, args.plan)
	budgetsOf(mainDir, topic)  # refused here at once when the plan's budgets are not valid
	pid = detached(startArgv(args), logPathOf(topic))
	return announce("started", topic, pid, commonDir, worktreePathOf(mainDir, topic))


def answerDetached(args):
	"""answer --background: the same checks as the foreground answer, then the answer in a detached process. That process
	answers only the stop checked here (its checkpoint), and a second answer to the same stop is refused while the first one's
	process lives: it would be lost there, or reach a stop the person has not seen."""
	commonDir, topic, worktree = lifeOf(args)
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
	from driver import store  # the graph library: only commands that run the graph reach this

	with store.openCheckpointer(databasePath()) as saver:
		checkpoint = checkpointOf(*answerableGraph(saver, run, mainRootOf(commonDir), topic, args.decision))
	pid = detachedForStop(answerArgv(args), topic, run, checkpoint)
	return announce("answer sent", topic, pid, commonDir, worktree)


def detachedForStop(argv, topic, run, checkpoint):
	"""The pid of a detached process that answers only the stop at checkpoint; refused while another one works on that stop."""
	record = os.path.join(runDirOf(run), config.driverValue("driver_answer_file_name"))
	sent = run_control.readJson(record) or {}
	if sent.get("checkpoint") == checkpoint and run_control.isRunning(sent):
		raise Refused(f"run {run} is working on an answer to this stop already (pid {sent['pid']}); this one was not sent")
	name = config.driverValue("driver_answer_checkpoint_env_var")
	os.environ[name] = checkpoint  # inherited by the detached process alone
	try:
		pid = detached(argv, logPathOf(topic))
	finally:
		del os.environ[name]
	run_control.writeJson(record, {"checkpoint": checkpoint, "pid": pid, "start": run_control.startTimeOf(pid)})
	return pid


# ---- the environment tests (environment_node.py)

def runOrRefused(commonDir, topic):
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
	return run


def environmentStop(saver, commonDir, topic, run, checkpoint=None):
	"""(graph, cfg, state values, view) of a run that waits at a stop of the environment tests; Refused otherwise. checkpoint:
	the stop an earlier process checked."""
	from driver import environment_node  # the graph library: only the commands that run the graph reach this

	budgets = runBudgets(run, mainRootOf(commonDir), topic)
	graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainRootOf(commonDir)), mainRootOf(commonDir),
		kind=runGraphKind(runDirOf(run)), budgets=budgets)
	cfg = threadOf(run)
	snapshot = graph.get_state(cfg)
	verifyRunBudgets(run, budgets, snapshot.values)
	view = environment_node.waitingOf(snapshot.values) if "needs_decision" in snapshot.next else {}
	if not view:
		raise Refused(f"run {run} does not wait at a stop of the environment tests")
	if checkpoint and checkpointOf(graph, cfg) != checkpoint:
		raise Refused(f"run {run} went on to another stop after this command was given; nothing was done")
	return graph, cfg, snapshot.values, view


def chosenModes(view, mode, cases):
	"""{case id: mode} of the cases the person named by number (all without numbers), {} without a mode."""
	from driver import verification_modes

	if mode is None:
		if cases:
			raise Refused("case numbers need a mode: name it, for example green-green")
		return {}
	if not view["cases"]:
		raise Refused("the topic only takes marked tests out: a removal has no mode, approve it with a reason alone")
	if mode not in verification_modes.APPROVABLE:
		raise Refused(f"{mode!r} is not a mode to approve: {', '.join(verification_modes.APPROVABLE)}")
	return dict.fromkeys(chosenCases(view, cases), mode)


def chosenCases(view, cases):
	"""The ids of the cases with these numbers in the list of view, every case without numbers."""
	numbered = {str(case["number"]): case["id"] for case in view["cases"]}
	chosen = [number.strip() for number in cases.split(",")] if cases else list(numbered)
	unknown = [number for number in chosen if number not in numbered]
	if unknown:
		raise Refused(f"no case {', '.join(repr(number) for number in unknown)} in the list (1 to {len(numbered)})")
	return [numbered[number] for number in chosen]


def approvalFor(args, values, view):
	"""The resume value of environment-approve: refused unless the tests are still the ones the stop shows."""
	from driver import environment_config, environment_node

	if view["status"] not in environment_node.APPROVABLE_AT:
		raise Refused(f"the stop is not one an approval answers: {view['status']}")
	modes = chosenModes(view, args.mode, args.cases)
	try:
		now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
		approvals = environment_node.approvalsFor(view, modes, args.reason, now)
		current = environment_node.currentRequests(values["cwd"])
	except (ValueError, environment_config.EnvironmentFault) as error:
		raise Refused(str(error)) from error
	if current != view["requests"]:
		raise Refused("the tests changed since the list was shown: nothing was approved")
	return {environment_node.approveKey(): approvals}


def environmentApprove(args):
	from langgraph.types import Command  # the graph library: only the commands that run the graph reach this

	from driver import environment_node, store

	commonDir, topic, worktree = lifeOf(args)
	run = runOrRefused(commonDir, topic)
	if args.background:
		with store.openCheckpointer(databasePath()) as saver:
			graph, cfg, values, view = environmentStop(saver, commonDir, topic, run)
			approvals = approvalFor(args, values, view)
			checkpoint = checkpointOf(graph, cfg)
		pid = detachedForStop(environmentApproveArgv(args), topic, run, checkpoint)
		print(environment_node.approvalText(approvals[environment_node.approveKey()]))
		return announce("approval sent", topic, pid, commonDir, worktree)
	checkpoint = os.environ.pop(config.driverValue("driver_answer_checkpoint_env_var"), None)  # set by detachedForStop
	with runLock(commonDir, worktree), store.openCheckpointer(databasePath()) as saver:
		requireUnlocked(worktree)
		graph, cfg, values, view = environmentStop(saver, commonDir, topic, run, checkpoint)
		approvals = approvalFor(args, values, view)
		print(environment_node.approvalText(approvals[environment_node.approveKey()]))
		run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
		with recordingGroups(run):
			runTracked(graph, Command(resume=approvals), cfg, commonDir, worktree, run)
		return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)


def environmentApproveArgv(args):
	argv = ["environment-approve", "--topic", args.topic, f"--reason={args.reason}"]  # the = form: a reason may start with a dash
	argv += [f"--mode={args.mode}"] if args.mode is not None else []
	return argv + ([f"--cases={args.cases}"] if args.cases else [])


def testableHead(run, values, view):
	"""The HEAD environment-test may run: the one the stop shows, which the gates checked, in a clean worktree, approved as it
	is; Refused otherwise."""
	from driver import environment_node, merge_git

	cwd = values["cwd"]
	if values.get("last_node") != environment_node.NODE or view["status"] not in environment_node.TESTABLE_AT:
		raise Refused(f"run {run} does not wait for a run of the environment tests: its stop is {view['status']}")
	if environment_node.unapproved(view["requests"], values.get(environment_node.APPROVAL)):
		raise Refused("the environment tests are not approved as they are now")
	head = git.git(cwd, "rev-parse", "HEAD").strip()
	if not head == view["head"] == values.get("checked_head"):
		raise Refused(f"HEAD is {head}; the stop asked for {view['head']} and the gates checked {values.get('checked_head')}")
	leftovers = merge_git.leftoversOf(cwd)
	if leftovers:
		raise Refused(f"the worktree is not clean: {'; '.join(leftovers[:5])}")
	groups = liveGroups(runDirOf(run))
	if groups:
		raise Refused(f"run {run} still has live process groups {', '.join(map(str, groups))}: stop the run first")
	return head


def environmentTest(args):
	from langgraph.types import Command  # the graph library: only the commands that run the graph reach this

	from driver import environment_config, environment_node, environment_run, merge_git, store

	commonDir, topic, worktree = lifeOf(args)
	run = runOrRefused(commonDir, topic)
	try:
		if args.background:
			with store.openCheckpointer(databasePath()) as saver:
				graph, cfg, values, view = environmentStop(saver, commonDir, topic, run)
				testableHead(run, values, view)
				checkpoint = checkpointOf(graph, cfg)
			pid = detachedForStop(["environment-test", "--topic", args.topic], topic, run, checkpoint)
			return announce("environment tests started", topic, pid, commonDir, worktree)
		checkpoint = os.environ.pop(config.driverValue("driver_answer_checkpoint_env_var"), None)  # set by detachedForStop
		with runLock(commonDir, worktree), store.openCheckpointer(databasePath()) as saver:
			requireUnlocked(worktree)
			graph, cfg, values, view = environmentStop(saver, commonDir, topic, run, checkpoint)
			head = testableHead(run, values, view)
			run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
			attempt = environment_run.attemptPath(runDirOf(run))
			with recordingGroups(run):
				try:
					environment_run.takeRecords(environment_run.Subject(values["cwd"], run, topic, view["base"], head),
						runDirOf(run), values[environment_node.APPROVAL])
				except environment_config.EnvironmentFault as error:
					run_control.writeJson(attempt, {"head": head, "error": str(error), "at": time.time()})
					raise
				removeIfExists(attempt)
				runTracked(graph, Command(resume={environment_node.testedKey(): {"head": head}}), cfg, commonDir, worktree, run)
			return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)
	except (environment_config.EnvironmentFault, merge_git.Failed) as error:
		print(f"error: {error}; no record was written, the run still waits", file=sys.stderr)
		return exitCode("error")


def start(args):
	if args.background:
		return startDetached(args)
	mainDir = os.path.realpath(args.main)
	commonDir = requireMainCheckout(mainDir)
	topic = checkTopic(args.topic)
	startInputs(args, mainDir, topic)
	worktree = checkStart(mainDir, topic, args.branch, args.plan)
	conversation = budgetsOf(mainDir, topic)  # refused before anything is written
	from driver import store  # the graph library: only the commands that run the graph reach this

	with runLock(commonDir, worktree), store.openCheckpointer(databasePath()) as saver:
		nonce = readNonce(commonDir, topic)
		if nonce is not None:
			existing = checkRun(f"{topic}-{nonce}")
			if runOpen(saver, existing, mainDir, runBudgets(existing, mainDir, topic)):
				raise Refused(f"{config.driverValue('driver_already_started_reason')}: topic {topic}; answer or status it")
		nonce = secrets.token_hex(8)
		run = checkRun(f"{topic}-{nonce}")
		os.makedirs(runDirOf(run), exist_ok=True)
		writeRunGraphKind(runDirOf(run), graphKindOf(args.branch))
		resolvedBudgets = writeBudgetSnapshot(runDirOf(run), conversation)
		graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainDir), mainDir, kind=runGraphKind(runDirOf(run)),
			budgets=resolvedBudgets)
		writeNonce(commonDir, topic, nonce)  # publish the run only after its graph kind and budget snapshot are durable
		run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
		cfg = threadOf(run)
		state = {"run": run, "cwd": mainDir, "main_dir": mainDir, "topic": topic, "branch": args.branch,
			"plan": planPath(topic), "test_plan": planPath(topic), "failed_rounds": 0, "role_budgets": resolvedBudgets}
		if args.target:
			state["target"] = args.target
		with recordingGroups(run):
			runTracked(graph, state, cfg, commonDir, worktree, run)
		return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)


def answer(args):
	if args.background:
		return answerDetached(args)
	from langgraph.types import Command  # the graph library: only the commands that run the graph reach this

	from driver import store

	commonDir, topic, worktree = lifeOf(args)
	checkpoint = os.environ.pop(config.driverValue("driver_answer_checkpoint_env_var"), None)  # set by answerDetached
	with runLock(commonDir, worktree):
		if os.path.isdir(worktree):
			requireUnlocked(worktree)
		run = runOfTopic(commonDir, topic)
		if run is None:
			raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
		with store.openCheckpointer(databasePath()) as saver:
			graph, cfg = answerableGraph(saver, run, mainRootOf(commonDir), topic, args.decision, checkpoint)
			run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
			with recordingGroups(run):
				runTracked(graph, Command(resume=args.decision), cfg, commonDir, worktree, run)
			return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)


def checkpointOf(graph, cfg):
	return graph.get_state(cfg).config["configurable"]["checkpoint_id"]


def answerableGraph(saver, run, mainDir, topic, decision, checkpoint=None):
	"""The run's graph and config when its checkpoint exists, waits for an answer and takes this one (minor_fix.decisionChoices:
	read from the state, so a run that stopped under an older driver is judged by the same rule); validates its budget
	snapshot first. checkpoint: the stop the answer was given to, when it was checked by an earlier process."""
	# the graph library: only commands that run the graph reach this
	from driver import decisions, minor_fix

	budgets = runBudgets(run, mainDir, topic)
	kind = runGraphKind(runDirOf(run))
	graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainDir), mainDir, kind=kind, budgets=budgets)
	cfg = threadOf(run)
	snapshot = graph.get_state(cfg)
	if not snapshot.values:
		raise Refused(f"run {run} does not exist")
	if not set(WAITING_NODES) & set(snapshot.next):
		hint = " (a stopped run continues with resume)" if snapshot.next else ""
		raise Refused(f"run {run} is not waiting for a decision (waiting at: {', '.join(snapshot.next) or 'nothing'})"
			f"{hint}")
	if checkpoint and checkpointOf(graph, cfg) != checkpoint:
		raise Refused(f"run {run} went on to another stop after this answer was given; nothing was answered")
	if "needs_decision" in snapshot.next:
		refused = decisions.refusalOf(decision, minor_fix.decisionChoices(snapshot.values, kind == HOT_FIX_KIND))
		if refused:
			raise Refused(refused)
	verifyRunBudgets(run, budgets, snapshot.values)
	return graph, cfg


def resumableGraph(saver, run, mainDir, topic):
	"""The run's graph and config when the run can continue from its checkpoint; Refused with the reason otherwise."""
	graph = compileGraph(saver, runEvidence(run), crapJudgeFor(mainDir), mainDir, kind=runGraphKind(runDirOf(run)),
		budgets=runBudgets(run, mainDir, topic))
	cfg = threadOf(run)
	snapshot = graph.get_state(cfg)
	verifyRunBudgets(run, runBudgets(run, mainDir, topic), snapshot.values)
	control = run_control.readJson(run_control.controlPath(runDirOf(run))) or {}
	reason = resumeRefusal(snapshot.values, list(snapshot.next), run_control.isRunning(control),
			liveGroups(runDirOf(run)), run)
	if reason is not None:
		raise Refused(reason)
	return graph, cfg


def resumeDetached(args):
	"""resume --background: the same checks as the foreground resume, here, then the resume in a detached process."""
	commonDir, topic, worktree = lifeOf(args)
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
	from driver import store  # the graph library: only the commands that run the graph reach this

	with store.openCheckpointer(databasePath()) as saver:
		resumableGraph(saver, run, mainRootOf(commonDir), topic)
	pid = detached(resumeArgv(args), logPathOf(topic))
	return announce("resume sent", topic, pid, commonDir, worktree)


def resume(args):
	"""Continues a stopped or killed run from its checkpoint: the graph runs from the unfinished node (LangGraph's input None),
	under the same run lock, SIGTERM handling and process-group records as start and answer."""
	if args.background:
		return resumeDetached(args)
	from driver import store  # the graph library: only the commands that run the graph reach this

	commonDir, topic, worktree = lifeOf(args)
	with runLock(commonDir, worktree):
		if os.path.isdir(worktree):
			requireUnlocked(worktree)
		run = runOfTopic(commonDir, topic)
		if run is None:
			raise Refused(f"topic {topic} has no run: nothing was started (start one from the main checkout)")
		with store.openCheckpointer(databasePath()) as saver:
			graph, cfg = resumableGraph(saver, run, mainRootOf(commonDir), topic)
			run_control.recordRunStart(runDirOf(run), run, topic, worktree, logPathOf(topic))
			with recordingGroups(run):
				runTracked(graph, None, cfg, commonDir, worktree, run)
			return finishUp(graph, cfg, saver, commonDir, topic, worktree, run)


def promote(args):
	"""Moves the topic to the front of the waiting runs of the merge queue, right behind the run that merges now (the
	`wt queue first <topic>` of the person). Refused for a topic that is not in the queue, and for the head: it merges now
	and keeps its turn. Run from the main checkout (the queue is one per main checkout)."""
	try:
		commonDir = git.gitDirs(os.getcwd())[1]
	except git.GitError as error:
		raise Refused(f"the current directory is not a git checkout: {error}") from error
	topic = checkTopic(args.topic)
	try:
		place = merge_queue.queueAt(commonDir).promote(topic)
	except merge_queue.QueueError as error:
		raise Refused(str(error)) from error
	if place == merge_queue.HEAD:
		raise Refused(f"topic {topic} is merging now (place {place} of the merge queue): it keeps its turn")
	print(f"{topic} is now place {place} of the merge queue (place {merge_queue.HEAD} merges now)")
	return exitCode("done")


def runStartedAt(records, run):
	"""The time of the run's first graph record (its first node start), or None when the progress file has none for the run."""
	graph = config.driverValue("driver_progress_graph_role")
	for record in records:
		if record.get("role") == graph and record.get("run") == run and isinstance(record.get("ts"), (int, float)):
			return float(record["ts"])
	return None


def paneActivity(document, records):
	"""Include a role that started since the last checkpoint and count the same repair events as the report."""
	run = document["thread"]
	activity = run_status.RunActivity(run, None)
	for record in records:
		activity.observe(record)
	activity.apply(document)
	try:
		rows = execution_report.Reports(stateDir()).get_events(run)
	except (OSError, ValueError, TypeError, KeyError):
		return
	if rows[0].get("metrics_version") == 1:
		document["repairs"] = sum("repair" in row for row in rows)


def status(args):
	commonDir, topic, worktree = lifeOf(args)
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started")
	document = readStatusOf(run)
	if document.get("environment"):
		from driver import environment_run
		document["environment"]["last_attempt"] = run_control.readJson(environment_run.attemptPath(runDirOf(run)))
	if not args.json:
		print("\n".join(run_status.textLines(document)))
		return exitCode("done")
	control = run_control.readJson(run_control.controlPath(runDirOf(run))) or {}
	records = progressRecords(adapter.progressPathIn(commonDir, worktree))
	paneActivity(document, records)
	standing = merge_queue.queueAt(commonDir).standing(run)
	print(json.dumps(run_status.statusDocument(document, worktree, topic, control, records, standing=standing, startedAt=runStartedAt(records, run)),
		sort_keys=True, default=str))
	return exitCode("done")


NOTHING_TO_STOP = {
	"waiting": "the wait is kept: answer it with answer (stop does not end a waiting run)",
	"ended": "the run ended: nothing to stop",
	"not-started": "the run never started: nothing to stop",
	"stopped": "the run is already stopped: resume continues it",
}


def stop(args):
	"""Ends a running run (its process, then its recorded groups). A run that is not running keeps its state: an ended run stays
	ended, a run waiting at an interrupt keeps its wait, a run that never started stays not-started. Prints the state before and
	after."""
	commonDir, topic, worktree = lifeOf(args)
	run = runOfTopic(commonDir, topic)
	if run is None:
		raise Refused(f"topic {topic} has no run: nothing was started")
	before = stateNow(run)
	summary = run_control.stopRun(runDirOf(run))
	acted = summary["run_pid"] is not None or bool(summary["groups"])
	after = stateNow(run)
	lines = [f"stopped: run {run}" if acted else f"not stopped: run {run}", f"state before: {before}", f"state after: {after}"]
	if acted:
		emit(progressSink(commonDir, worktree), run, config.driverValue("driver_progress_stop_event"), groups=summary["groups"],
			forced=summary["forced"])
		lines += [
			f"run process: {summary['run_pid'] if summary['run_pid'] is not None else 'not running'}",
			f"killed by SIGKILL after the grace period: {'yes' if summary['forced'] else 'no'}",
			f"process groups killed: {', '.join(str(pgid) for pgid in summary['groups']) or 'none'}",
		]
	else:
		lines.append(NOTHING_TO_STOP.get(before, "nothing to stop"))
	print("\n".join(lines))
	return exitCode("done")


def parser():
	top = argparse.ArgumentParser(prog="python3 -m driver.minor_fix_run",
		description="Start, answer, read or stop a topic's worktree life (driver/minor_fix_run.py).")
	commands = top.add_subparsers(dest="command", required=True)
	begin = commands.add_parser("start", help="start a topic's life from the main checkout (one run per topic life)")
	begin.add_argument("--main", required=True, help="the main checkout")
	begin.add_argument("--topic", required=True, help="the topic: the last part of the branch")
	begin.add_argument("--branch", help="the topic's branch, type/scope/topic (default: the plan's Branch line)")
	begin.add_argument("--plan", help="the plan file (default: <main>/plans/topics/<topic>.md)")
	begin.add_argument("--target", help="the target branch (default: the configured one)")
	begin.add_argument(BACKGROUND_FLAG, dest="background", action="store_true",
		help="detach the run and return at once (its log and progress file are printed)")
	resume = commands.add_parser("answer", help="answer a waiting stop (needs-decision or pr-merged) and resume the same run")
	resumeTarget = resume.add_mutually_exclusive_group(required=True)
	resumeTarget.add_argument("--worktree", help="the topic's worktree")
	resumeTarget.add_argument("--topic", help="the topic: run from the repository's checkout")
	resume.add_argument("--decision", required=True, help="the person's decision text; a stop caused by a gate error takes only "
		"retry, repair qa [note] or repair dev [note] (a hot fix: retry or repair worker [note]), see status")
	resume.add_argument(BACKGROUND_FLAG, dest="background", action="store_true",
		help="detach the answer's run and return at once (its log and progress file are printed)")
	continued = commands.add_parser("resume", help="continue a stopped or killed run from its checkpoint (same thread)")
	continuedTarget = continued.add_mutually_exclusive_group(required=True)
	continuedTarget.add_argument("--worktree", help="the topic's worktree")
	continuedTarget.add_argument("--topic", help="the topic: run from the repository's checkout")
	continued.add_argument(BACKGROUND_FLAG, dest="background", action="store_true",
		help="detach the resumed run and return at once (its log and progress file are printed)")
	read = commands.add_parser("status", help="print a topic's run state")
	readTarget = read.add_mutually_exclusive_group(required=True)
	readTarget.add_argument("--worktree", help="the topic's worktree")
	readTarget.add_argument("--topic", help="the topic: run from the repository's checkout")
	read.add_argument("--json", action="store_true", help="print the state as one JSON object")
	halt = commands.add_parser("stop", help="end a running run: its role processes and gate processes are killed")
	haltTarget = halt.add_mutually_exclusive_group(required=True)
	haltTarget.add_argument("--worktree", help="the topic's worktree")
	haltTarget.add_argument("--topic", help="the topic: run from the repository's checkout")
	approve = commands.add_parser("merge", help="approve a run stopped for review (a held merge): it merges and finishes")
	approve.add_argument("--topic", required=True, help="the topic: run from the repository's checkout")
	approve.add_argument(BACKGROUND_FLAG, dest="background", action="store_true",
		help="detach the merge's run and return at once (its log and progress file are printed)")
	approve.set_defaults(worktree=None)  # lifeOf takes the topic's worktree from the topic
	environmentParsers(commands)
	first = commands.add_parser("promote", help="move a topic waiting in the merge queue to the front (behind the run that merges now)")
	first.add_argument("--topic", required=True, help="the topic: run from the main checkout")
	return top


def environmentParsers(commands):
	allow = commands.add_parser("environment-approve", help="approve the environment tests a stop lists, each with its verification mode")
	allow.add_argument("--topic", required=True, help="the topic: run from the repository's checkout")
	allow.add_argument("--mode", help="the mode of the cases named by --cases (default: every case is red-green)")
	allow.add_argument("--cases", default="", help="the cases' numbers in the stop's list, separated by commas (default: all)")
	allow.add_argument("--reason", required=True, help="why: kept with the approval and in the execution report")
	trial = commands.add_parser("environment-test", help="run the approved environment tests for the HEAD the stop names")
	trial.add_argument("--topic", required=True, help="the topic: run from the repository's checkout")
	for command in (allow, trial):
		command.add_argument(BACKGROUND_FLAG, dest="background", action="store_true", help="detach it and return at once")
		command.set_defaults(worktree=None)  # lifeOf takes the topic's worktree from the topic


HANDLERS = {"start": start, "answer": answer, "resume": resume, "status": status, "stop": stop, "promote": promote, "merge": merge,
	"environment-approve": environmentApprove, "environment-test": environmentTest}
ERRORS = (config.ConfigError, git.GitError, crap_gate.LimitsError, OSError)


def main(argv):
	args = parser().parse_args(argv)
	for name in config.driverValue("driver_child_env_drop_names"):
		os.environ.pop(name, None)  # before any child process: a role's claude never inherits the session's variables
	try:
		with interruptOnTerm():
			return HANDLERS[args.command](args)
	except KeyboardInterrupt:
		print("interrupted: the run stopped at once; its role processes were killed by the interrupt path", file=sys.stderr)
		return exitCode("done")
	except Refused as error:
		print(f"refused: {error}", file=sys.stderr)
		return exitCode("refused")
	except ERRORS as error:
		print(f"error: {error}", file=sys.stderr)
		return exitCode("error")


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
