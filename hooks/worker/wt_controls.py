#!/usr/bin/env python3
"""What a person (the wt-pane buttons), auto mode or `wt ...` may do for each topic: the one place that decides.

Usage: wt_controls.py <main checkout> [--local on|off]
       wt_controls.py driver-status <main checkout> <topic>   one topic's driver run for wt_queue.py: {"phase", "doc", "why"}

Prints {"schema": 1, "controls": [row, ...], "plans_visible": bool, "queue": [item, ...], "planned": [...],
"flow_mode": "origin"|"local" (the main checkout's, homeconfig.flowMode) or null with "flow_mode_error": why
it can't be read (an invalid <main>/.hook-only/flow-mode record, a broken config/registry/env.json), so the pane shows
the error instead of a mode. "queue_limits": wt_queue.limits ({"workers", "usd", "source": {limit: home |
local | repo}}, the pane shows each effective limit with its source) or "queue_error"} and, with --local,
"local_blocker": why the flow mode can't switch that way now, or null. "plans_visible" is false when <main>/plans is
missing or empty: Claude Code's sandbox mounts an empty folder over it, and a planning checkout always holds at least
plans/repo-plan.md, so a caller can say so instead of showing every topic as "no estimate yet". Schema 1 is the
contract: a field removed or renamed means schema 2.

A row: {"topic", "action": "launch"|"resume"|"stop" (absent: nothing to send; "why" then says why), "why", "held",
"auto": {"ok": bool, "why"}, "phase" (the driver's phase: running, waiting, stopped, ended, none, unknown), "human"
({"line"}), "driver" (the driver's status --json document), "merge": {"reason", "files"} (a held merge the person
approves: the pane's merge button, `wt merge <topic>`), "promote": {"position", "length"} (a run queued behind the merge
queue's head: `wt queue first <topic>`), "decision": [{"name", "text"}] (what a wait is waiting for), "status_error" when
the run status can't be read}.

Decisions from the driver status document (driverRow):
  running             action "stop"
  waiting, held merge "merge": the person approves it (`wt merge`); the driver's own refusal says why it can't
  waiting, other      no action: the question with the answers it takes (decision) and the typed `wt resume <topic>
                      <decision>` (why); a wait of the environment tests names its `wt env` commands instead
  stopped             action "resume" (run again: the driver's resume)
  not started, ended  action "launch" when the plan's Branch line names a branch (driverStartArgs), else why
  queued, not head    "promote" (`wt queue first <topic>`, the driver's promote)
  auto                never stop, never across a HOLD, never a wait (autoOf)
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
from wt_topics import TOPIC, topics, worktreeOf  # noqa: E402

SCHEMA = 1
LOOSENED_KIND = "config-loosened"
INVALID_KIND = "config-invalid"
HERE = Path(__file__).resolve().parent
HOLD_WHY = "the worktree has an agent-guard ALERT or HOLD, and the user decides it first"


def autoOf(row, phase=None):
	"""Module doc, auto: whether auto mode may submit this row's action."""
	if row.get("action") == "stop":
		return {"ok": False, "why": f"already running (run {row.get('run')})"}
	if not row.get("action"):
		return {"ok": False, "why": row.get("why") or "nothing to start"}
	if row["held"]:
		return {"ok": False, "why": HOLD_WHY}
	if phase == "orphan":
		return {"ok": False, "why": f"run {row.get('run')} has no end (orphan): the person resumes it, and wt resume "
			"closes it first"}
	return {"ok": True}


# The driver (driver, the LangGraph flow engine) runs a topic's life. Its CLI (status --json) is the one place that
# knows the run's state, so every decision below comes from it. The command line is the one driver_uv_args pins
# (driver/config.py driverUvCommand), run from the main checkout with the driver package on PYTHONPATH.
DRIVER_ROOT = HERE.parent.parent  # the directory that holds the driver package: the installation root
# The child puts the driver's root (its first argument) on sys.path, then runs the driver's CLI as __main__ (no environment).
DRIVER_BOOT = ("import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
	"runpy.run_module('driver.minor_fix_run', run_name='__main__', alter_sys=True)")
NO_RUN = "has no run"  # the driver's refusal for a topic that was never started
# How long each kind of driver command may take: the keys of home.json's hooks section that driverCommand reads.
START_TIMEOUT = "wt_driver_start_timeout_seconds"  # start, resume, answer, merge, the environment commands
STATUS_TIMEOUT = "wt_driver_status_timeout_seconds"  # status --json, promote
STOP_TIMEOUT = "wt_driver_stop_timeout_seconds"  # stop (synchronous: its grace period)
TIMEOUTS_SECTION = "hooks"
PHASE_OF_STATE = {"running": "running", "waiting": "waiting", "stopped": "ended", "ended": "ended", "not-started": "none"}


def driverConfig():
	"""The driver's config module (driver/config.py: home.json's driver section and the uv pin), imported from DRIVER_ROOT."""
	if str(DRIVER_ROOT) not in sys.path:
		sys.path.insert(0, str(DRIVER_ROOT))
	import driver.config as driverCfg  # noqa: E402  (the driver package is not on the path until here)
	return driverCfg


def driverCommand(mainDir, args, timeoutKey):
	"""The driver's CLI (python -m driver.minor_fix_run ARGS) under the uv command the driver pins, run from the main checkout
	(its --topic commands find the repository there), stopped after the seconds home.json hooks.<timeoutKey> sets
	(one of START_TIMEOUT, STATUS_TIMEOUT, STOP_TIMEOUT). Returns (returncode, stdout, stderr); a command that can't
	start, times out or has no readable time limit is a failure with its text in stderr, never an exception."""
	cfg = driverConfig()
	try:
		timeout = homeconfig.get(TIMEOUTS_SECTION, timeoutKey)
		# nosemgrep: dangerous-subprocess-use-audit — configured uv runs fixed Python -c source; user controls only parsed arguments.
		out = subprocess.run([*cfg.driverUvCommand(), "python", "-c", DRIVER_BOOT, str(DRIVER_ROOT), *args], cwd=str(mainDir),
			capture_output=True, text=True, timeout=timeout)
	except (OSError, subprocess.TimeoutExpired, cfg.ConfigError, homeconfig.ConfigError, KeyError, TypeError,
			ValueError) as error:
		return 1, "", f"the driver command failed: {error}"
	return out.returncode, out.stdout, out.stderr


def driverStatus(mainDir, topic):
	"""The driver's status --json of the topic's run: (document, None), or (None, why) for a topic never started (why names
	NO_RUN) or a run whose state can't be read."""
	code, out, err = driverCommand(mainDir, ["status", "--topic", topic, "--json"], STATUS_TIMEOUT)
	if code != 0:
		return None, (err.strip() or out.strip() or "driver status failed")[-400:]
	try:
		document = json.loads(out)
	except ValueError:
		return None, "driver status printed no JSON"
	return (document, None) if isinstance(document, dict) else (None, "driver status printed no JSON object")


def hasRun(mainDir, topic):
	"""Whether the driver has a run for the topic: its thread marker (minor_fix_run.readNonce, one file per topic under the main
	checkout's git dir) is present. A file read, no subprocess. True when the git dir can't be read here (the driver then decides)."""
	gitDir = os.path.join(str(mainDir), ".git")
	if not os.path.isdir(gitDir):
		return True
	driverConfig()  # puts the driver package on sys.path
	from driver import minor_fix_run  # noqa: E402  (the driver package is not on the path until driverConfig ran)
	try:
		return minor_fix_run.readNonce(gitDir, topic) is not None
	except OSError:
		return True


def driverPromote(mainDir, topic):
	"""The driver's promote --topic (`wt queue first <topic>`): moves the topic to the front of the merge queue's waiting
	runs. (True, the driver's answer) or (False, the driver's refusal or failure, its text)."""
	code, out, err = driverCommand(mainDir, ["promote", "--topic", topic], STATUS_TIMEOUT)
	if code != 0:
		return False, (err.strip() or out.strip() or "driver promote failed")[-400:]
	return True, out.strip()


def runPhase(doc, why):
	"""The queue's reading of a driver run (wt_queue.driverDoc): running (running, or waiting at an interrupt), stopped,
	ended, not-started (the driver has no run for the topic) or unknown (unreadable, or a state nobody knows). Pure: the
	status document (None when it can't be had) and its why."""
	if doc is None:
		return "not-started" if why and NO_RUN in why else "unknown"
	state = doc.get("state")
	if state in ("running", "waiting"):
		return "running"
	if state in ("stopped", "ended", "not-started"):
		return state
	return "unknown"


def planBranch(mainDir, topic):
	"""The branch the topic's plan names (its Branch line, driver/plan_branch.py): (branch, None), or (None, why) when the plan
	is missing or its line is missing, repeated, malformed or for another topic. Nothing else is looked at: no branch, no worktree."""
	driverConfig()  # puts the driver package on sys.path
	from driver import plan_branch  # noqa: E402  (the driver package is not on the path until driverConfig ran)
	try:
		return plan_branch.branchInFile(plan_branch.planFileOf(str(mainDir), topic), topic), None
	except plan_branch.PlanBranchError as error:
		return None, str(error)


def plannedTopics(mainDir):
	"""The topics whose plan (plans/topics/<topic>.md, driver_topic_plan_dir) names a branch: the ones a launch can start, with
	or without a run."""
	driverConfig()  # puts the driver package on sys.path
	from driver import plan_branch  # noqa: E402  (the driver package is not on the path until driverConfig ran)
	try:
		names = os.listdir(plan_branch.topicPlanDirOf(str(mainDir)))
	except OSError:
		return []
	return [n[:-len(".md")] for n in names if n.endswith(".md") and TOPIC.match(n[:-len(".md")])
		and planBranch(mainDir, n[:-len(".md")])[0] is not None]


def driverStartArgs(mainDir, topic):
	"""The arguments of the driver's start for a topic: the driver takes the branch and the plan from the plan's Branch line,
	so the arguments carry neither. (args, None), or (None, why) naming what is missing."""
	branch, why = planBranch(mainDir, topic)
	if branch is None:
		return None, why
	return ["start", "--main", str(mainDir), "--topic", topic, "--background"], None


def driverLine(doc):
	"""The pane already shows the topic, current node and elapsed time above these counters."""
	lines = []
	if "planning_rounds" in doc:
		lines.append(f"planning {doc['planning_rounds']} · implementation {doc['implementation_rounds']}")
	repairs = f"repairs {doc['repairs']}" if "repairs" in doc else f"failed rounds {doc.get('rounds', 0)}"
	lines.append(f"{repairs} · judge calls {doc.get('judge_calls', 0)}")
	if doc.get("outcome") and doc.get("state") != "running":
		lines.append(f"outcome {doc['outcome']}")
	return "\n".join(lines)


def waitOf(topic, doc):
	"""What a waiting run asks: the typed command that answers it (why) and, with a message, the question (decision)."""
	environment = doc.get("environment") or {}
	attempt = (environment.get("last_attempt") or {}).get("error")
	why = f"waits at {doc.get('node')}: type wt resume {topic} <decision>"
	if environment.get("commands"):
		why = f"waits for the environment tests: type {' or '.join(environment['commands'])}"
	if not doc.get("message"):
		return {"why": why}
	text = "\n".join([str(doc["message"]), *([f"last environment run: {attempt}"] if attempt else []),
		*doc.get("answers", [])])  # the pane shows what each answer does
	return {"why": why, "decision": [{"name": doc.get("waiting_for") or "wait", "text": text}]}


def driverRow(mainDir, topic, doc):
	"""A pane row from the driver's status document (module doc, Decisions). The document itself goes along as "driver"
	(the pane draws the one desk and the elapsed time from it)."""
	driverConfig()  # puts the driver package on sys.path
	from driver import merge_queue  # noqa: E402  (the driver package is not on the path until driverConfig ran)
	state = doc.get("state", "unknown")
	row = {"topic": topic, "held": False, "phase": PHASE_OF_STATE.get(state, "unknown"), "human": {"line": driverLine(doc)},
		"driver": doc}
	if state == "running":
		row["action"] = "stop"
	elif state == "waiting" and doc.get("merge_held"):
		row["merge"] = {"reason": str(doc.get("message") or "the merge is held for review")[:300], "files": []}
	elif state == "waiting":
		row.update(waitOf(topic, doc))
	elif state == "stopped":
		row["action"] = "resume"  # the driver's resume (--background) continues a stopped run
	else:
		args, why = driverStartArgs(mainDir, topic)
		if args is None:
			row["why"] = why
		else:
			row["action"] = "launch"
	row["auto"] = autoOf(row, row["phase"])
	queue = doc.get("queue")
	if isinstance(queue, dict) and queue.get("position") not in (None, merge_queue.HEAD):
		row["promote"] = {"position": queue["position"], "length": queue.get("length")}
	return row


def control(mainDir, topic, phases=None):
	"""The row for one topic from the driver's status --json, or None when the topic has neither a run nor a worktree."""
	if not TOPIC.match(topic):
		return None
	doc, why = driverStatus(mainDir, topic) if hasRun(mainDir, topic) else (None, NO_RUN)
	if phases is not None:
		phases[topic] = (runPhase(doc, why), doc, why)
	if doc is None:
		if why is None or NO_RUN not in why:
			return {"topic": topic, "held": False, "phase": "unknown", "why": f"run status unreadable: {why}", "status_error": why,
				"auto": {"ok": False, "why": why}}
		if planBranch(mainDir, topic)[0] is None and not (worktreeOf(mainDir, topic) / ".git").is_file():
			return None  # neither a plan that names a branch nor a worktree: nothing to show
		doc = {"state": "not-started"}
	return driverRow(mainDir, topic, doc)


def controls(mainDir, phases=None):
	markers = Path(mainDir) / ".git" / driverConfig().driverValue("driver_thread_marker_dir_name")
	names = set(topics(mainDir)) | set(plannedTopics(mainDir))
	if markers.is_dir():
		names.update(p.name for p in markers.iterdir() if TOPIC.fullmatch(p.name) and p.is_file())
	return [row for row in (control(mainDir, t, phases) for t in sorted(names)) if row]


def behindOrigin(mainDir):
	"""Commits origin's copy of the currently checked-out branch that the local branch lacks; 0 when no origin
	remote exists and None when the branch/copy is unavailable or git cannot tell."""
	branch = subprocess.run(["git", "-C", str(mainDir), "symbolic-ref", "--quiet", "--short", "HEAD"],
		capture_output=True, text=True, timeout=10)
	if branch.returncode != 0:
		return None
	branch = branch.stdout.strip()
	remotes = subprocess.run(["git", "-C", str(mainDir), "remote"], capture_output=True, text=True, timeout=10)
	if remotes.returncode != 0:
		return None
	if "origin" not in remotes.stdout.split():
		return 0
	result = subprocess.run(["git", "-C", str(mainDir), "rev-list", "--count", f"{branch}..origin/{branch}"],
		capture_output=True, text=True, timeout=10)
	return int(result.stdout.strip() or 0) if result.returncode == 0 else None


def localBlocker(rows, wantOn, behind):
	"""Module doc, local: why the flow mode can't switch now, or None (a running topic is no reason)."""
	unstarted = [r["topic"] for r in rows if r.get("action") == "launch"]
	if unstarted:
		return (f"topic(s) planned but not launched ({', '.join(unstarted)}) started from the other mode's base; "
			"launch or remove them first")
	if wantOn and behind is None:
		return "can't compare the current branch with its origin copy (git rev-list failed)"
	if wantOn and behind:
		return f"the current branch is {behind} commit(s) behind its origin copy; git pull first"
	return None


def plansVisible(mainDir):
	try:
		return bool(os.listdir(Path(mainDir) / "plans"))
	except OSError:
		return False


def flowMode(mainDir):
	"""{"flow_mode": mode} or {"flow_mode": None, "flow_mode_error": why} (module doc)."""
	try:
		return {"flow_mode": homeconfig.flowMode(str(mainDir))}
	except (homeconfig.ConfigError, OSError) as error:
		return {"flow_mode": None, "flow_mode_error": f"flow mode unreadable: {error}"}


def announceLoosened(mainDir):
	"""Once per distinct set of safety values config/local.json loosens (homeconfig.loosened): one
	setting-loosened event (wt_events, topic "config"), which the pane shows once as a toast and the next prompt
	gets as context. The set is recorded first (state kind config-loosened), so a failed write (a sandboxed
	caller) sends nothing and an unchanged set stays quiet; never refuses anything. Errors are swallowed: a
	broken config shows through the controls themselves."""
	import clock
	import statefile
	import wt_events

	try:
		found = sorted(f"{item['key']} {item['change']}" for item in homeconfig.loosened())
		record = statefile.read(str(mainDir), LOOSENED_KIND)
		if (record or {}).get("loosened", []) == found:
			return
		statefile.write(str(mainDir), LOOSENED_KIND, {"schema": 1, "loosened": found, "seen_at": clock.isoNow()})
	except (homeconfig.ConfigError, statefile.StateError, OSError):
		return
	if found:
		wt_events.emit(mainDir, "setting-loosened", "config", "config/local.json loosens a safety setting: "
			+ "; ".join(found) + " (allowed; shown once per change)")


def invalidText(problem):
	"""The once-warning for one local.json problem (homeconfig.problems)."""
	return f"local {problem['key']} invalid ({problem['why']}), using home value"


def announceOnce(mainDir, kind, eventKind, texts):
	"""Tell each text once: under the state kind's lock, read the seen list, record the texts not in it (state
	kind `kind`, a multi-writer json kind holding {"schema": 1, "seen": [...], "seen_at"}), then emit one
	wt_events event (eventKind, topic "config") per new text. The lock makes the read, the record and the events
	one step, so two hook processes announcing the same text emit it once. The record is written before the events,
	so a failed write (StateError, OSError: a sandboxed caller) emits nothing and propagates to the caller."""
	import clock
	import statefile
	import wt_events

	with statefile.locked(str(mainDir), kind):
		record = statefile.read(str(mainDir), kind) or {}
		seen = list(record.get("seen", []))
		new = [text for text in texts if text not in seen]
		if not new:
			return
		statefile.write(str(mainDir), kind, {"schema": 1, "seen": seen + new, "seen_at": clock.isoNow()})
		for text in new:
			wt_events.emit(mainDir, eventKind, "config", text)


def announceInvalid(mainDir):
	"""Once per distinct local.json problem (homeconfig.problems: the reader already uses home.json's value):
	one setting-invalid event (wt_events, topic "config") with invalidText, which the pane shows once as a toast
	and the next prompt gets as context. Every problem seen is kept (state kind config-invalid) and recorded
	before its event, so it never repeats; when the record can't be written (a sandboxed caller) the problem
	goes to stderr instead and nothing is emitted. Never refuses anything; a broken home.json shows through
	the controls themselves."""
	import statefile

	try:
		found = [invalidText(p) for p in homeconfig.problems()]
	except (homeconfig.ConfigError, OSError):
		return
	if not found:
		return
	try:
		announceOnce(mainDir, INVALID_KIND, "setting-invalid", found)
	except (statefile.StateError, OSError) as error:
		print(f"wt_controls: config/local.json: {'; '.join(found)} (not recorded: {error})", file=sys.stderr)


def main(argv):
	if len(argv) == 4 and argv[1] == "driver-status":  # wt_queue.driverDoc: {"phase", "doc", "why"} as one JSON object
		doc, why = driverStatus(Path(argv[2]).resolve(), argv[3]) if TOPIC.match(argv[3]) else (None, "not a topic name")
		print(json.dumps({"phase": runPhase(doc, why), "doc": doc, "why": why}))
		return
	if len(argv) not in (2, 4) or (len(argv) == 4 and (argv[2] != "--local" or argv[3] not in ("on", "off"))):
		sys.exit("usage: wt_controls.py <main checkout> [--local on|off]")
	mainDir = Path(argv[1]).resolve()
	# Only this poll shares status reads. Queue scheduling always reads the driver afresh.
	phases = {}
	out = {"schema": SCHEMA, "controls": controls(mainDir, phases), "plans_visible": plansVisible(mainDir), **flowMode(mainDir)}
	try:
		import wt_queue  # the queue's own state (wt_queue.py status): topic, state, why, run, error
		queue = wt_queue.status(mainDir, phases)
		out["queue"], out["planned"], out["queue_limits"] = queue["items"], queue["planned"], queue["limits"]
	except Exception as error:  # the controls still print; the pane shows what failed
		out["queue"], out["planned"], out["queue_error"] = [], [], f"wt_queue.py status failed: {error}"
	announceLoosened(mainDir)
	announceInvalid(mainDir)
	if len(argv) == 4:
		wantOn = argv[3] == "on"
		out["local_blocker"] = localBlocker(out["controls"], wantOn, behindOrigin(mainDir) if wantOn else 0)
	print(json.dumps(out))


if __name__ == "__main__":
	main(sys.argv)
