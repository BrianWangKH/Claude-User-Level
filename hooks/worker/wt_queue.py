#!/usr/bin/env python3
"""The topic queue (local mode): plans the person approved run one after another, as many at once as the limits
allow, each started through the LangGraph driver (`wt launch <topic>`, the same path a typed launch takes) when its
dependencies are merged.

Usage:
  wt_queue.py tick <main checkout>     start whatever may start now (the LangGraph `wt queue` entry point); prints JSON
  wt_queue.py status <main checkout>   the queue with each item's state and why it waits; prints JSON
  wt_queue.py complete <main checkout> <topic> persist a verified merge before worktree cleanup
  wt_queue.py finish-check <main checkout> <topic>  the worktree path a finish can be recorded for (exit 1 with why)
  wt_queue.py finish <main checkout> <topic>        persist the finish after the worktree is really gone; prints its path
worker-control.py handles the person's `wt queue ...` prompts with add() / drop() (UserPromptSubmit: the
same trust as `wt launch`; agents can't write .hook-only/, so only the person's prompt fills the queue).

The planning session writes, per topic, in the main checkout (the person approves them by queueing):
  plans/topics/<topic>.md    the plan as handoff.md "Hand off" writes it, with its one `Branch: <type>/<scope>/<topic>` line
                             (driver_topic_plan_dir; the queue checks it exists)
                             (the driver reads that line: driver/plan_branch.py, the same reading `wt launch` makes)
  plans/queue/<topic>.json   {"branch": "<type>/<scope>/<topic>", "after": [topics], "resources": [tags],
                              "order": <int, optional: the planned order for the pane's "queue all">,
                              "estimate": {the cost-history.py estimate for queue planning: minutes, est_usd, ...}}
                              The branch must be the plan's Branch line.
status() also lists them as "planned" while they are neither in the queue nor have a worktree, so the
pane offers a button per topic (and one for all, by "order") instead of the person typing names.
State: <main>/.hook-only/queue/queue.json {"items": [{"topic", "added", "started", "done", "branch"}],
"completed": {topic: verified merge proof}, "finished": {topic: proof of the finished removal, same generation}},
under an exclusive flock on the registered queue state path;
every start and refusal to start is appended to log.jsonl.

Starting one: worker-control.py with the prompt `wt launch <topic>` (started_by "queue"), which calls the driver's
start --background: the driver makes the branch and the worktree from the plan's Branch line and copies the plan
into the worktree as plans/<topic>.md (the main copy is plans/topics/<topic>.md). The queue makes no worktree and writes no estimate file of its own.

A started topic's run is read from the driver's status (driverDoc: `wt_controls.py driver-status`, the driver is
run from there and not imported here): running or waiting at an interrupt is busy; stopped is not busy and
nothing restarts it (the person resumes it); ended is busy no longer, and without a merge into its recorded
target it is an error that holds its dependents; unknown (unreadable, a state nobody knows, or no run yet
after the queue's own start) is busy, so nothing starts on top of it. "Merged" comes from the merge state only
(isMerged, a completion proof when the worktree is gone), never from the run's state alone.

An item waits while, in order:
  - it is started already (its driver run decides what happens next; see above)
  - the subscription's usage is at a limit: the state kind quota-usage (<home>/state/quota/usage.json, written by
    quota-snapshot.py from the status line, read through statefile) says the 5-hour or the weekly window is at queue_max_five_hour_pct / queue_max_seven_day_pct or
    above and hasn't reset yet; a window past its resets_at counts as fresh. With no snapshot (a file without
    "schema": 1 reads as none), or one
    older than queue_quota_max_age_minutes with a window not reset since (usage only grows, and the
    workers report none), queue_quota_unknown decides: "wait" (the default) or "start". These are the
    person's, not the repo's: home.json budget only
  - a topic in "after" has no branch merged into its recorded target yet (a stuck one blocks only its dependents);
    one still waiting in the queue is not merged, and a merge record counts only from that topic's start in
    the queue and only for its current branch, so a topic name planned again doesn't inherit an old merge.
    Requeueing invalidates its prior completion proof; legacy done rows without an identity-bearing proof do not
    become dependency evidence after their worktree is removed.
  - its estimate alone is above queue_max_concurrent_usd: stuck, the person raises the limit or starts it
  - the busy topics already number queue_workers_max, or their estimates plus its own exceed
    queue_max_concurrent_usd. A busy topic's estimate is its queue spec's est_usd (the driver reports no USD),
    0.0 for a topic without a spec
  - it shares a resource tag with a busy topic (tags are the repo's: opaque words such as an API quota's
    name; two topics with the same tag never run together)
Items go in the person's order; a waiting item doesn't hold back a later one that may start.
Limits: home.json budget queue_workers_max and queue_max_concurrent_usd, with local.json overrides.
Local mode only (homeconfig.flowMode of the main checkout): "after" reads each dependency's recorded target
from its live worktree; completion proofs preserve the result after cleanup.
Done items leave: once a started topic's branch is merged, completion is persisted while its worktree record
still exists; after cleanup, a normal tick marks it "done" and moves plans/queue/<topic>.json to
<main>/.hook-only/archive/<topic>/queue/; status shows it as merged for queue_done_linger_minutes
(home.json budget), then it is removed. status() prunes too (under the lock; skipped where .hook-only/ is
read-only, e.g. the planning session's sandboxed Bash, which then only reads), so a merged topic leaves
the pane, which polls status, even when no run ends and nobody types `wt queue` (otherwise a merged
topic stays listed until the next tick). Starts and failed starts are events (wt_events.py).
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import hookonly  # noqa: E402
import clock  # noqa: E402
import statefile  # noqa: E402
import wt_events  # noqa: E402
import wt_topics  # noqa: E402

QUOTA_KIND = "quota-usage"  # state-registry, location home: quota-snapshot.py's file
DRIVER_ROOT = HERE.parent.parent  # the directory that holds the driver package: src/ here, ~/.claude once applied
WT_CONTROLS = HERE / "wt_controls.py"  # the driver's status is read through its driver-status command (no import: wt_controls imports this module)
WORKER_CONTROL = HERE / "worker-control.py"
# Above wt_controls' own driver status timeout (hooks.wt_driver_status_timeout_seconds, 60 s) plus the start of the run.
DRIVER_STATUS_TIMEOUT_SECONDS = 90
BUSY_PHASES = ("running", "unknown")
BRANCH = re.compile(r"^(feature|fix|plannedfix|hotfix)/[a-z0-9]+/([a-z0-9]+(?:-[a-z0-9]+){1,3})$")
TAG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class Refused(Exception):
	pass


def _stampMoment(value):
	"""Read current offset stamps and legacy local timestamps or epoch done values."""
	if isinstance(value, (int, float)):
		return datetime.fromtimestamp(value).astimezone()
	if not isinstance(value, str):
		raise ValueError(f"invalid queue timestamp {value!r}")
	try:
		return clock.parse(value)
	except ValueError:
		legacy = datetime.fromisoformat(value)
		return legacy.astimezone() if legacy.tzinfo is None else legacy


def _ageSeconds(value, now=None):
	now = clock.now() if now is None else (datetime.fromtimestamp(now).astimezone() if isinstance(now, (int, float)) else now)
	return (now - _stampMoment(value)).total_seconds()


def queueDir(mainDir):
	return Path(hookonly.stateDir(str(mainDir), "queue"))


def loadState(mainDir):
	return wt_topics.loadJson(queueDir(mainDir) / "queue.json") or {"items": []}


def saveState(mainDir, state):
	queueDir(mainDir).mkdir(parents=True, exist_ok=True)
	path = queueDir(mainDir) / "queue.json"
	path.with_suffix(".tmp").write_text(json.dumps(state, indent=1), encoding="utf-8")
	path.with_suffix(".tmp").replace(path)


def log(mainDir, **entry):
	queueDir(mainDir).mkdir(parents=True, exist_ok=True)
	with open(queueDir(mainDir) / "log.jsonl", "a", encoding="utf-8") as f:
		f.write(json.dumps({"t": clock.isoNow(), **entry}) + "\n")


class Locked:
	def __init__(self, mainDir):
		queueDir(mainDir).mkdir(parents=True, exist_ok=True)
		# nosemgrep: open-never-closed — the context manager stores this lock handle and closes it in __exit__.
		self.file = open(queueDir(mainDir) / "lock", "w", encoding="utf-8")

	def __enter__(self):
		fcntl.flock(self.file, fcntl.LOCK_EX)
		return self

	def __exit__(self, *exc):
		self.file.close()


def git(mainDir, *args):
	return subprocess.run(["git", "-C", str(mainDir), *args], capture_output=True, text=True, timeout=30)


def limits(mainDir):
	"""The person's home.json/local.json queue limits and their source."""
	out, source = {}, {}
	for limit, key in (("workers", "queue_workers_max"), ("usd", "queue_max_concurrent_usd")):
		out[limit] = homeconfig.get("budget", key)
		source[limit] = homeconfig.source("budget", key)
	out["source"] = source
	return out


def driverPlanBranch():
	"""The driver's plan reader (driver/plan_branch.py), with the driver package put on the path first."""
	if str(DRIVER_ROOT) not in sys.path:
		sys.path.insert(0, str(DRIVER_ROOT))
	from driver import plan_branch  # noqa: E402  (the driver package is not on the path until here)
	return plan_branch


def planBranchOf(mainDir, topic):
	"""The branch the topic's plan names in its Branch line, read by the driver's own reader (driver/plan_branch.py),
	so the queue and `wt launch` agree; Refused with the reason when the plan names none."""
	plan_branch = driverPlanBranch()
	try:
		return plan_branch.branchInFile(plan_branch.planFileOf(str(mainDir), topic), topic)
	except plan_branch.PlanBranchError as error:
		raise Refused(f"{topic}: {error}")


def spec(mainDir, topic):
	"""The planning session's queue entry, checked; raises Refused with what is wrong."""
	folder = Path(mainDir) / "plans" / "queue"
	data = wt_topics.loadJson(folder / f"{topic}.json")
	if data is None:
		raise Refused(f"no plans/queue/{topic}.json")
	plan_branch = driverPlanBranch()
	if not os.path.isfile(plan_branch.planFileOf(str(mainDir), topic)):
		raise Refused(f"no {plan_branch.topicPlanRelOf(topic)}")
	planned = planBranchOf(mainDir, topic)
	match = BRANCH.match(str(data.get("branch") or ""))
	if not match or match.group(2) != topic:
		raise Refused(f"plans/queue/{topic}.json: branch must be <feature|fix|plannedfix|hotfix>/<scope>/{topic}")
	if data["branch"] != planned:
		raise Refused(f"plans/queue/{topic}.json: branch {data['branch']} is not the Branch line of "
			f"{plan_branch.topicPlanRelOf(topic)} ({planned})")
	estimate = data.get("estimate")
	if not isinstance(estimate, dict) or not isinstance(estimate.get("minutes"), (int, float)) \
			or not isinstance(estimate.get("est_usd"), (int, float)):
		raise Refused(f"plans/queue/{topic}.json: estimate needs minutes and est_usd (cost-history.py estimate)")
	after, resources = data.get("after") or [], data.get("resources") or []
	if not all(isinstance(t, str) and wt_topics.TOPIC.match(t) for t in after):
		raise Refused(f"plans/queue/{topic}.json: after must list topic names")
	if not all(isinstance(t, str) and TAG.match(t) for t in resources):
		raise Refused(f"plans/queue/{topic}.json: resources must be short lowercase tags")
	order = data.get("order")
	if order is not None and not isinstance(order, int):
		raise Refused(f"plans/queue/{topic}.json: order must be a whole number")
	return {"branch": data["branch"], "after": after, "resources": resources, "estimate": estimate, "order": order}


def recordedMerge(mainDir, topic, since=None, tips=()):
	"""Whether the driver merge node (or `wt merge`) recorded merging topic (hookonly.stateDir(<main>, "auto-merge")/merges.jsonl).

	A topic name can be planned again after its merge, and the old record must not count for the new one:
	a record counts only when it is not older than `since` (the queue item's start, local time like the
	record's "t") and, when the topic's branch exists (`tips`, its commit ids), only when its merge commit
	contains one of those tips."""
	try:
		lines = (Path(hookonly.stateDir(str(mainDir), "auto-merge")) / "merges.jsonl").read_text(encoding="utf-8").splitlines()
	except OSError:
		return False
	for line in lines:
		try:
			record = json.loads(line)
		except ValueError:
			continue
		if not isinstance(record, dict) or record.get("topic") != topic:
			continue
		if since:
			try:
				if _stampMoment(record.get("t")) < _stampMoment(since):
					continue
			except (TypeError, ValueError):
				continue
		commit = record.get("commit")
		if tips and not (isinstance(commit, str) and any(
				git(mainDir, "merge-base", "--is-ancestor", tip, commit).returncode == 0 for tip in tips)):
			continue
		return True
	return False


def isMerged(mainDir, topic, branchOf, since=None):
	"""Whether topic's branch is merged into its recorded target (the queue spec's branch, else any local
	branch named */*/<topic>): a merge the driver merge node or `wt merge` recorded (recordedMerge: from `since` on,
	for the branch that exists now), or a branch tip that main contains off its first-parent line, i.e.
	brought in by a merge commit. Being an ancestor alone is not enough: a branch just created from main,
	with no commit yet, is an ancestor too (a queued topic would show "merged" the moment it started,
	and a topic waiting `after` it would have started at its first run's end). A fast-forward merge nobody
	recorded counts as not merged; local mode always merges --no-ff."""
	worktree = wt_topics.worktreeOf(mainDir, topic)
	if not worktree.exists():
		raise Refused(f"{topic}: its worktree is missing; the target-branch record is required to decide whether it merged")
	target = homeconfig.integrationBranch(str(worktree), "local")
	branches = [branchOf(topic)] if branchOf(topic) else [
		line.strip() for line in git(mainDir, "for-each-ref", "--format=%(refname:short)",
			f"refs/heads/*/*/{topic}").stdout.splitlines() if line.strip()]
	tips = []
	for b in branches:
		tip = git(mainDir, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}")
		if tip.returncode == 0:
			tips.append(tip.stdout.strip())
	if recordedMerge(mainDir, topic, since, tips):
		return True
	firstParent = None
	for tip in tips:
		if git(mainDir, "merge-base", "--is-ancestor", tip, target).returncode != 0:
			continue
		if firstParent is None:
			firstParent = set(git(mainDir, "rev-list", "--first-parent", target).stdout.split())
		if tip not in firstParent:
			return True
	return False


def _completionProofValid(mainDir, proof, generation=None):
	"""A durable completion needs an identity-bearing generation, exact branch tip and existing target ref."""
	if not isinstance(proof, dict):
		return False
	branch, tip, target, proofGeneration = (proof.get("branch"), proof.get("tip"), proof.get("target"),
		proof.get("generation"))
	if not all(isinstance(value, str) and value for value in (branch, tip, target, proofGeneration)):
		return False
	if generation is not None and proofGeneration != generation:
		return False
	current = git(mainDir, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
	ref = f"refs/remotes/{target}" if target.startswith("origin/") else f"refs/heads/{target}"
	return (current.returncode == 0 and current.stdout.strip() == tip
		and git(mainDir, "rev-parse", "--verify", "--quiet", ref).returncode == 0
		and git(mainDir, "merge-base", "--is-ancestor", tip, ref).returncode == 0)

def dependencyMerged(mainDir, topic, branchOf, queued):
	"""Require either a live merge for the current queued attempt or its identity-checked proof."""
	item = queued.get(topic)
	proof = queued.get("_completed", {}).get(topic)
	invalidated = queued.get("_completion_invalidated", {}).get(topic)
	if item is not None:
		generation = item.get("generation")
		if invalidated and generation != invalidated:
			return False
		if not item.get("started") or item.get("error"):
			return False
		if item.get("done"):
			if _completionProofValid(mainDir, proof, generation):
				return True
			worktree = wt_topics.worktreeOf(mainDir, topic)
			return worktree.exists() and isMerged(mainDir, topic, branchOf, since=item.get("started"))
		worktree = wt_topics.worktreeOf(mainDir, topic)
		if not worktree.exists():
			return _completionProofValid(mainDir, proof, generation)
		return isMerged(mainDir, topic, branchOf, since=item.get("started"))
	if invalidated:
		return False
	if _completionProofValid(mainDir, proof):
		return True
	worktree = wt_topics.worktreeOf(mainDir, topic)
	if worktree.exists():
		return isMerged(mainDir, topic, branchOf)
	if topic in queued.get("_completed", {}):
		# A legacy or malformed proof is known but cannot establish completion; keep the
		# dependency waiting instead of treating it as an unknown/missing topic.
		return False
	raise Refused(f"{topic}: its worktree is missing; no queued completion or valid proof exists")

def byTopic(state):
	"""The queue's items by topic; a topic queued again after a done item maps to its newest item."""
	items = {item["topic"]: item for item in state["items"]}
	items["_completed"] = state.get("completed", {})
	items["_completion_invalidated"] = state.get("completion_invalidated", {})
	return items


def driverDoc(mainDir, topic):
	"""The driver's status of the topic's run, read through `wt_controls.py driver-status` (the driver runs from there):
	(phase, document, why). phase: running (running, or waiting at an interrupt), stopped, ended, not-started (no run),
	or unknown (unreadable: why says what)."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — runs the installed worker-control status command through sys.executable with argv fields.
		result = subprocess.run([sys.executable, str(WT_CONTROLS), "driver-status", str(mainDir), topic],
			capture_output=True, text=True, timeout=DRIVER_STATUS_TIMEOUT_SECONDS)
		out = json.loads(result.stdout)
	except (OSError, subprocess.TimeoutExpired, ValueError) as error:
		return "unknown", None, f"driver status unreadable: {error}"
	if not isinstance(out, dict) or out.get("phase") not in ("running", "stopped", "ended", "not-started", "unknown"):
		return "unknown", None, f"driver status printed no phase: {(result.stderr or result.stdout).strip()[-200:]}"
	return out["phase"], out.get("doc"), out.get("why")


def driverPhases(mainDir, state, observed=None):
	"""{topic: (phase, document, why)} for every topic the queue started and has not finished, and every topic with a
	worktree that is not a finished queue item. Reuse observations from this pane poll only. Otherwise read driverDoc
	once per topic. A started topic with no run yet is unknown so nothing may start on top of it."""
	started = {i["topic"] for i in state["items"] if i.get("started") and not i.get("done") and not i.get("error")}
	finished = {i["topic"] for i in state["items"] if i.get("done")}
	phases = {}
	for topic in sorted((set(wt_topics.topics(mainDir)) - finished) | started):
		if observed is not None and topic in observed:
			phase, doc, why = observed[topic]
		else:
			phase, doc, why = driverDoc(mainDir, topic)
		if phase == "not-started" and topic in started:
			phase, why = "unknown", "the driver shows no run yet after the queue's start"
		phases[topic] = (phase, doc, why)
	return phases


def busyOf(mainDir, phases):
	"""{topic: (usd, resources)} for the busy topics (BUSY_PHASES): a run running or waiting, or one whose state can't be
	read. The usd is the topic's queue estimate (the driver reports none), 0.0 for a topic with no spec; the
	resources are its spec's."""
	busy = {}
	for topic, (phase, _doc, _why) in phases.items():
		if phase not in BUSY_PHASES:
			continue
		try:
			entry = spec(mainDir, topic)
			busy[topic] = (float(entry["estimate"]["est_usd"]), set(entry["resources"]))
		except Refused:
			busy[topic] = (0.0, set())
	return busy


def quotaReason(now=None):
	"""Why the subscription's usage stops new starts now (module doc), or None. A snapshot of another schema
	(a schema-less file included) reads as none: usage unknown."""
	now = time.time() if now is None else now
	defaults = homeconfig.load("budget")
	snap = statefile.read(None, QUOTA_KIND)
	limitOf = {"five_hour": float(defaults["queue_max_five_hour_pct"]),
		"seven_day": float(defaults["queue_max_seven_day_pct"])}
	unknown = None
	if snap is None:
		unknown = "no usage snapshot (quota-snapshot.py in the status line writes it)"
	else:
		live = {w: snap[w] for w in limitOf if isinstance(snap.get(w), dict) and snap[w].get("resets_at", 0) > now}
		for window, w in live.items():
			if float(w.get("used_percentage", 0)) >= limitOf[window]:
				until = time.strftime("%Y-%m-%d %H:%M", time.localtime(w["resets_at"]))
				return f"{window} usage {w['used_percentage']:.0f}% >= {limitOf[window]:.0f}% until {until}"
		age = (now - float(snap.get("at", 0))) / 60
		if live and age > float(defaults["queue_quota_max_age_minutes"]):
			unknown = f"usage snapshot is {age:.0f} min old (queue_quota_max_age_minutes {defaults['queue_quota_max_age_minutes']})"
	if unknown and defaults["queue_quota_unknown"] != "start":
		return f"usage unknown: {unknown}; an interactive session's status line refreshes it (queue_quota_unknown wait)"
	return None


def sourceOf(cap, limit):
	"""", from <source>" for a limit's message (limits()), or "" when the caller gave no source."""
	source = (cap.get("source") or {}).get(limit)
	return f", from {source}" if source else ""


def waitReason(mainDir, item, entry, busy, cap, quota=None, queued=None):
	"""Why item can't start now (module doc, the order of the checks), or None."""
	def branchOf(topic):
		try:
			return spec(mainDir, topic)["branch"]
		except Refused:
			return None
	if quota:
		return quota
	pending = [t for t in entry["after"] if not dependencyMerged(mainDir, t, branchOf, queued or {})]
	if pending:
		return f"waits for {', '.join(pending)} to be merged into its recorded target"
	usd = float(entry["estimate"]["est_usd"])
	if usd > cap["usd"]:
		return f"stuck: its estimate ${usd} alone is above queue_max_concurrent_usd ${cap['usd']}{sourceOf(cap, 'usd')}"
	if len(busy) >= cap["workers"]:
		return f"{len(busy)} worker(s) busy (queue_workers_max {cap['workers']}{sourceOf(cap, 'workers')})"
	total = sum(u for u, _ in busy.values())
	if total + usd > cap["usd"]:
		return f"busy estimates ${total:.2f} + ${usd} exceed queue_max_concurrent_usd ${cap['usd']}{sourceOf(cap, 'usd')}"
	shared = sorted({tag for _, tags in busy.values() for tag in tags} & set(entry["resources"]))
	if shared:
		return f"shares {', '.join(shared)} with a busy topic"
	return None


def launch(mainDir, topic, workerControl=None):
	"""`wt launch <topic>` through worker-control.py as typed: its driveRun starts the driver (start --background), which
	makes the branch and the worktree from the plan's Branch line. Returns the context text. "started_by" is "queue"
	(worker-control passes it on; the driver's run record does not keep it). Refused with the reason when no launch."""
	# nosemgrep: dangerous-subprocess-use-audit — starts the installed worker-control script through sys.executable with a fixed prompt.
	result = subprocess.run([sys.executable, str(workerControl or WORKER_CONTROL)], input=json.dumps(
		{"prompt": f"wt launch {topic}", "cwd": str(mainDir), "started_by": "queue"}), capture_output=True, text=True, timeout=60)
	try:
		out = json.loads(result.stdout or "{}")
	except ValueError:
		out = {}
	if out.get("decision") == "block":
		raise Refused(out.get("reason") or "worker-control refused")
	context = (out.get("hookSpecificOutput") or {}).get("additionalContext")
	if result.returncode != 0 or not context:
		raise Refused(f"worker-control.py gave no launch: {(result.stderr or result.stdout).strip()[-300:]}")
	return context


def complete(mainDir, topic):
	"""Persist a verified merge while the topic worktree and target record still exist."""
	mainDir = Path(mainDir)
	with Locked(mainDir):
		state = loadState(mainDir)
		item = next((row for row in reversed(state["items"])
			if row["topic"] == topic and not row.get("done")), None)
		worktree = wt_topics.worktreeOf(mainDir, topic)
		if item is None and state.get("completion_invalidated", {}).get(topic):
			raise Refused(f"{topic}: a requeued completion was invalidated; verify it through the current queue attempt")
		if not worktree.is_dir():
			raise Refused(f"{topic}: worktree missing; cannot verify its recorded target")
		branch = git(worktree, "symbolic-ref", "--quiet", "--short", "HEAD")
		if branch.returncode:
			raise Refused(f"{topic}: worktree has no branch")
		branch = branch.stdout.strip()
		if branch.rsplit("/", 1)[-1] != topic:
			raise Refused(f"{topic}: worktree branch {branch!r} does not match topic")
		if not isMerged(mainDir, topic, lambda name: branch if name == topic else None,
				since=(item or {}).get("started")):
			raise Refused(f"{topic}: branch is not merged into its recorded target")
		target = homeconfig.integrationBranch(str(worktree), "local")
		tip = git(mainDir, "rev-parse", "--verify", f"refs/heads/{branch}")
		if tip.returncode:
			raise Refused(f"{topic}: branch disappeared while recording completion")
		generation = (item or {}).get("generation") or state.get("completion_invalidated", {}).get(topic) or uuid.uuid4().hex
		state.setdefault("completed", {})[topic] = {"branch": branch, "tip": tip.stdout.strip(),
			"target": target, "done": clock.isoNow(), "started": (item or {}).get("started"),
			"generation": generation}
		state.setdefault("completion_invalidated", {}).pop(topic, None)
		if item is not None:
			item["generation"] = generation
			item["done"] = state["completed"][topic]["done"]
			item["branch"] = branch
			item.pop("error", None)
		saveState(mainDir, state)


def _finishable(mainDir, state, topic):
	"""The topic's worktree path when its finish can be recorded: its merged record still verifies (branch tip and
	target) and its worktree is gone from disk. Refused with the reason otherwise."""
	if not _completionProofValid(mainDir, state.get("completed", {}).get(topic)):
		raise Refused(f"{topic}: no merged record to finish (complete it before the removal)")
	worktree = wt_topics.worktreeOf(mainDir, topic)
	if worktree.exists():
		raise Refused(f"{topic}: worktree {worktree} is still on disk; a removal that failed part-way leaves it "
			"unregistered: remove it by hand, then run finish again")
	return worktree


def finishable(mainDir, topic):
	"""The worktree path a finish can be recorded for (_finishable), read under the lock."""
	mainDir = Path(mainDir)
	with Locked(mainDir):
		return _finishable(mainDir, loadState(mainDir), topic)


def finish(mainDir, topic):
	"""Persist the finish once the topic's worktree is really gone: a second record next to the merged one, with the same
	generation. Idempotent. Returns the worktree path. Merged records are not changed here."""
	mainDir = Path(mainDir)
	with Locked(mainDir):
		state = loadState(mainDir)
		worktree = _finishable(mainDir, state, topic)
		completed = state["completed"][topic]
		finished = state.setdefault("finished", {})
		if finished.get(topic, {}).get("generation") != completed["generation"]:
			finished[topic] = {"branch": completed["branch"], "tip": completed["tip"],
				"generation": completed["generation"], "finished": clock.isoNow()}
			saveState(mainDir, state)
	return worktree


def _runGone(mainDir, item, nowMoment):
	"""Whether a started item has no run that can still show: its run ended or stopped, or it shows not-started once the
	queue_start_grace_seconds after the start have passed. A run whose detached start has not written its run yet is
	not-started for a moment, so inside the grace it is not gone (unknown never is either)."""
	phase = driverDoc(mainDir, item["topic"])[0]
	if phase in ("ended", "stopped"):
		return True
	grace = float(homeconfig.load("budget")["queue_start_grace_seconds"])
	return phase == "not-started" and _ageSeconds(item["started"], nowMoment) > grace


def prune(mainDir, state, now=None):
	"""Module doc, done items: mark, archive the queue spec, and drop those done longer than the linger."""
	nowMoment = clock.now() if now is None else datetime.fromtimestamp(now).astimezone()
	linger = float(homeconfig.load("budget")["queue_done_linger_minutes"]) * 60
	before = json.dumps(state, sort_keys=True)
	kept = []
	for item in state["items"]:
		topic = item["topic"]
		proof = state.get("completed", {}).get(topic)
		proof_matches = (item.get("done") and item.get("generation")
			and isinstance(proof, dict) and proof.get("generation") == item.get("generation")
			and _completionProofValid(mainDir, proof, item.get("generation")))
		if proof_matches:
			archived = Path(homeconfig.archivePath(mainDir, topic)) / "queue"
			archived.mkdir(parents=True, exist_ok=True)
			source = Path(mainDir) / "plans" / "queue" / f"{topic}.json"
			if source.exists():
				shutil.move(str(source), str(archived / source.name))
		if item.get("started") and not item.get("error") and not item.get("done") \
				and not wt_topics.worktreeOf(mainDir, topic).exists() \
				and _runGone(mainDir, item, nowMoment):
			# no run is live and the worktree is gone with no verified completion: nothing can be checked now
			item["error"] = (f"{topic}: its worktree disappeared before verified completion was persisted; "
				"the recorded target can no longer be checked")
			log(mainDir, topic=topic, event="completion missing", why=item["error"])
		if item.get("done") and _ageSeconds(item["done"], nowMoment) > linger:
			log(mainDir, topic=topic, event="removed")
			continue
		kept.append(item)
	state["items"] = kept
	return json.dumps(state, sort_keys=True) != before


def tick(mainDir, start=None, quota=quotaReason):
	"""Start every item that may start now, in order. Returns [{"topic", "started"|"waits"|"error"}]."""
	mainDir = Path(mainDir)
	if homeconfig.flowMode(str(mainDir)) != "local":
		return []
	start = start or (lambda topic, entry: launch(mainDir, topic))
	out = []
	with Locked(mainDir):
		state = loadState(mainDir)
		if prune(mainDir, state):
			saveState(mainDir, state)
		cap = limits(mainDir)
		phases = None  # the drivers' status, read once for the tick (and by the first item that needs it)
		for item in state["items"]:
			if item.get("started"):
				continue
			topic = item["topic"]
			try:
				entry = spec(mainDir, topic)
			except Refused as error:
				out.append({"topic": topic, "error": str(error)})
				continue
			if phases is None:
				phases = driverPhases(mainDir, state)
			why = waitReason(mainDir, item, entry, busyOf(mainDir, phases), cap, quota(), queued=byTopic(state))
			if why:
				out.append({"topic": topic, "waits": why})
				continue
			try:
				context = start(topic, entry)
			except Refused as error:
				item["started"] = clock.isoNow()
				item["error"] = str(error)
				log(mainDir, topic=topic, event="start failed", why=str(error))
				wt_events.emit(mainDir, "queue-failed", topic, str(error))
				out.append({"topic": topic, "error": str(error)})
				saveState(mainDir, state)
				continue
			item["started"] = clock.isoNow()
			phases[topic] = ("running", None, None)  # counts at once: no more than the limits in one tick
			log(mainDir, topic=topic, event="started", context=context)
			wt_events.emit(mainDir, "queue-started", topic, context.removeprefix("wt: ")[:200])
			out.append({"topic": topic, "started": context})
			saveState(mainDir, state)
	return out


def add(mainDir, topics):
	"""The person's `wt queue <topic>...`: appended in that order, each spec checked first."""
	mainDir = Path(mainDir)
	if homeconfig.flowMode(str(mainDir)) != "local":
		raise Refused("the queue runs in local mode only (wt local on): it needs the topics' recorded targets to know what is merged")
	with Locked(mainDir):
		state = loadState(mainDir)
		queued = {item["topic"] for item in state["items"] if not item.get("started")}
		for topic in topics:
			if not wt_topics.TOPIC.match(topic):
				raise Refused(f"not a topic name: {topic}")
			spec(mainDir, topic)
			if topic in queued:
				raise Refused(f"{topic} is queued already")
			if wt_topics.worktreeOf(mainDir, topic).exists():
				raise Refused(f"{topic} has a worktree already: start it with wt launch")
		for topic in topics:
			generation = uuid.uuid4().hex
			state.setdefault("completed", {}).pop(topic, None)
			state.setdefault("completion_invalidated", {})[topic] = generation
			state["items"].append({"topic": topic, "added": clock.isoNow(), "generation": generation})
			log(mainDir, topic=topic, event="queued")
		saveState(mainDir, state)


def drop(mainDir, topic):
	"""The person's `wt queue drop <topic>`: an item not started yet, or one whose start failed."""
	with Locked(Path(mainDir)):
		state = loadState(mainDir)
		kept = [i for i in state["items"] if i["topic"] != topic or (i.get("started") and not i.get("error"))]
		if len(kept) == len(state["items"]):
			raise Refused(f"{topic} is not waiting in the queue")
		state["items"] = kept
		log(mainDir, topic=topic, event="dropped")
		saveState(mainDir, state)


def startedMerged(mainDir, item, entry, state):
	"""Whether a started topic's branch is merged now: isMerged while its worktree exists; with no worktree (the driver's
	finish step removed it, or the start is not yet a worktree) only a completion proof counts."""
	if entry is None:
		return False
	topic = item["topic"]
	try:
		return isMerged(mainDir, topic, lambda t: entry["branch"] if t == topic else None, since=item["started"])
	except Refused:
		return _completionProofValid(mainDir, state.get("completed", {}).get(topic), item.get("generation"))


def runLine(phase, doc, why):
	"""The queue's line for a started topic whose run has not ended: the driver's state and the node it is at."""
	if phase == "unknown":
		return f"driver status unreadable: {why}"
	where = f" at {doc['node']}" if doc and doc.get("node") else ""
	return f"driver run {phase}{where}"


def status(mainDir, observed=None):
	"""Every item with its state: waiting (and why), started (its driver run), merged, or error."""
	mainDir = Path(mainDir)
	try:
		with Locked(mainDir):
			state = loadState(mainDir)
			if prune(mainDir, state):
				saveState(mainDir, state)
	except OSError:
		# Read-only here (the planning session's sandboxed Bash can't write .hook-only/): show without pruning;
		# the pane and the hooks, outside the sandbox, prune on their next call.
		state = loadState(mainDir)
	cap = limits(mainDir) if homeconfig.integrationBranch(str(mainDir), "local") else {"workers": 0, "usd": 0.0, "source": {}}
	phases = driverPhases(mainDir, state, observed)
	busy = busyOf(mainDir, phases)
	rows = []
	linger = float(homeconfig.load("budget")["queue_done_linger_minutes"]) * 60
	for item in state["items"]:
		topic = item["topic"]
		row = {"topic": topic}
		if item.get("done"):
			if _ageSeconds(item["done"]) <= linger:
				rows.append({"topic": topic, "state": "merged"})
			continue
		try:
			entry = spec(mainDir, topic)
		except Refused as error:
			entry, row["error"] = None, str(error)
		if item.get("error"):
			row["error"] = item["error"]
		elif item.get("started"):
			phase, doc, why = phases.get(topic, ("unknown", None, "driver status not read"))
			if startedMerged(mainDir, item, entry, state):
				row["state"] = "merged"
			elif phase == "ended":
				row["error"] = f"driver run ended without a merge into its target (outcome {(doc or {}).get('outcome') or 'none'})"
			else:
				row["state"] = "started"
				row["why"] = runLine(phase, doc, why)
		elif entry is not None:
			row["state"] = "waiting"
			row["why"] = waitReason(mainDir, item, entry, busy, cap, quotaReason(), queued=byTopic(state)) \
				or "starts at the next tick"
		rows.append(row)
	return {"local": homeconfig.flowMode(str(mainDir)) == "local", "limits": cap, "items": rows, "planned": planned(mainDir, state)}


def planned(mainDir, state):
	"""plans/queue/<topic>.json not in the queue and without a worktree, by "order" then name: what the
	pane offers to queue. A broken spec is listed with its error, so the planning session sees it."""
	folder = Path(mainDir) / "plans" / "queue"
	try:
		names = sorted(n[:-5] for n in os.listdir(folder) if n.endswith(".json"))
	except OSError:
		return []
	known = {item["topic"] for item in state["items"]}
	rows = []
	for topic in names:
		if not wt_topics.TOPIC.match(topic) or topic in known or wt_topics.worktreeOf(mainDir, topic).exists():
			continue
		try:
			entry = spec(mainDir, topic)
			rows.append({"topic": topic, "order": entry["order"], "after": entry["after"],
				"est_usd": entry["estimate"]["est_usd"]})
		except Refused as error:
			rows.append({"topic": topic, "error": str(error)})
	big = 10 ** 9
	return sorted(rows, key=lambda r: (r.get("order") if isinstance(r.get("order"), int) else big, r["topic"]))


def main(argv):
	if len(argv) == 4 and argv[1] == "complete":
		complete(argv[2], argv[3])
		return
	if len(argv) == 4 and argv[1] in ("finish", "finish-check"):
		try:
			path = finish(argv[2], argv[3]) if argv[1] == "finish" else finishable(argv[2], argv[3])
		except Refused as error:
			sys.exit(str(error))
		print(path)
		return
	if len(argv) != 3 or argv[1] not in ("tick", "status"):
		sys.exit("usage: wt_queue.py tick|status <main checkout> | complete|finish|finish-check <main checkout> <topic>")
	print(json.dumps(tick(argv[2]) if argv[1] == "tick" else status(argv[2])))


if __name__ == "__main__":
	main(sys.argv)
