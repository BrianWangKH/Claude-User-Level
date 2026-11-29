"""The per-agent budget state file, <checkout>/.hook-only/budget/<agent_id>.json: every write of it goes through
here (subagent_budget.py writes and removes it; the quality gates, crap-gate.py and mutation.py, mark and settle
their waits in it). It has three writers, so every read-modify-write and every write holds the file's lock,
<agent_id>.json.lock beside it (fcntl.flock, exclusive; hooks/RULES.md S9), and the file is replaced atomically
(a temporary file in the same directory, then os.replace), so a reader never sees half a file. Readers
(subagent_budget.py's checks, skill repo-plan's worker-status.py, the wt-pane mod) read it directly. The file has
no "schema" field and no registry entry.

- write(root, agentId, state): the whole state (subagent_budget.py: the claimed budget, or {"error"} when the
  claim failed); remove(root, agentId): the round ended (SubagentStop).
- removeStaleStates(stateDir): SubagentStart's sweep of the budget directory's .json files (and their .lock
  files) older than 7 days (left behind when a session died before SubagentStop).
- markWait / excludeWait / releaseOrphanWait: a gate holding the agent (below); activeWaits: the holds still
  within their limit (worker-stop.py).
- openRounds(root, headroom): the rounds that can still make tool calls (dispatch_guard.py's one-writer check).
"""

import contextlib
import fcntl
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import clock
import hookonly

STALE_SECONDS = 7 * 24 * 3600
LOCK_SUFFIX = ".lock"


def statePath(root, agentId):
	return os.path.join(hookonly.stateDir(root, "budget"), f"{agentId}.json")


@contextlib.contextmanager
def locked(root, agentId):
	"""Hold the state file's lock for one read-modify-write (module doc)."""
	path = statePath(root, agentId) + LOCK_SUFFIX
	os.makedirs(os.path.dirname(path), exist_ok=True)
	handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
	try:
		fcntl.flock(handle, fcntl.LOCK_EX)
		yield
	finally:
		os.close(handle)


def replaceState(path, state):
	"""Write state to path atomically (module doc)."""
	directory = os.path.dirname(path)
	os.makedirs(directory, exist_ok=True)
	handle, temporary = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
	try:
		with os.fdopen(handle, "w", encoding="utf-8") as f:
			json.dump(state, f)
		os.replace(temporary, path)
	except BaseException:
		if os.path.exists(temporary):
			os.remove(temporary)
		raise


def readState(path):
	with open(path, encoding="utf-8") as f:
		return json.load(f)


def write(root, agentId, state):
	"""The agent's whole budget state (subagent_budget.py writeState / writeErrorState)."""
	with locked(root, agentId):
		replaceState(statePath(root, agentId), state)


def remove(root, agentId):
	"""The round ended (subagent_budget.py at SubagentStop); no state is fine."""
	with locked(root, agentId):
		try:
			os.remove(statePath(root, agentId))
		except FileNotFoundError:
			pass


def removeStaleStates(stateDir):
	if not os.path.isdir(stateDir):
		return
	cutoff = clock.now().timestamp() - STALE_SECONDS
	for name in os.listdir(stateDir):
		path = os.path.join(stateDir, name)
		try:
			if name.endswith((".json", ".json" + LOCK_SUFFIX)) and os.path.getmtime(path) < cutoff:
				os.remove(path)
		except OSError:
			pass


def markWait(root, agentId, what, maxSeconds):
	"""Record that a gate now holds the agent, so status displays can tell waiting from working.

	Adds "hook_wait": {"since", "what", "max_seconds"} to subagent_budget.py's state
	(.hook-only/budget/<agent_id>.json); excludeWait removes it when the wait ends. maxSeconds is the
	hook's timeout (qg_common.hookTimeout): the hold never outlasts it, so a mark older than that was left by a hook
	Claude Code cancelled, which releaseOrphanWait settles. Never fails the gate."""
	if not agentId:
		return
	stateFile = statePath(root, agentId)
	try:
		with locked(root, agentId):
			state = readState(stateFile)
			state["hook_wait"] = {"since": clock.now().timestamp(), "what": what, "max_seconds": maxSeconds}
			replaceState(stateFile, state)
	except (OSError, ValueError, TypeError):
		pass


def excludeWait(root, agentId, seconds, at=None):
	"""Take a gate's wait out of the agent's time budget and its recorded minutes.

	A gate on SubagentHandback can hold the agent for minutes (the mutation scan, the coverage run). That
	is hook time, not the agent's work, and no plan can size it. Shifts `started` in subagent_budget.py's
	state (.hook-only/budget/<agent_id>.json) forward, drops the "hook_wait" mark markWait left, and logs
	a HookWait event that cost-history.py rows subtracts from the round's actual minutes; the event carries the
	mark's "what" (what the hook waited for: "mutation scan", "coverage run", ...; null when there was no mark). A
	wait under a second only drops the mark. `at` (epoch seconds) dates the event; default now (the time source,
	lib/clock.py)."""
	if not agentId:
		return
	with locked(root, agentId):
		excludeLocked(root, agentId, seconds, at)


def excludeLocked(root, agentId, seconds, at):
	"""excludeWait with the lock already held."""
	budgetDir = hookonly.stateDir(root, "budget")
	stateFile = statePath(root, agentId)
	counted = seconds >= 1
	mark = None
	try:
		state = readState(stateFile)
		mark = state.pop("hook_wait", None)
		if counted:
			state["started"] = float(state["started"]) + seconds
		if counted or mark is not None:
			replaceState(stateFile, state)
	except (OSError, ValueError, KeyError, TypeError):
		pass
	if not counted:
		return
	os.makedirs(budgetDir, exist_ok=True)
	with open(os.path.join(budgetDir, "events.jsonl"), "a", encoding="utf-8") as f:
		f.write(
			json.dumps(
				{
					"t": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(clock.now().timestamp() if at is None else at)),
					"event": "HookWait",
					"agent_id": agentId,
					"seconds": round(seconds, 1),
					"what": (mark.get("what") or None) if isinstance(mark, dict) else None,
				}
			)
			+ "\n"
		)


def activeWaits(root):
	"""The gates holding an agent of this checkout now, each within its own limit: [{"agent_id", "agent_type",
	"what", "held_seconds", "max_seconds"}] from the "hook_wait" marks markWait left. A mark past its max_seconds (a
	hook Claude Code cancelled, releaseOrphanWait's case) or without one holds nothing: the gate's own limit decides,
	never this reader. Unreadable files are skipped. Read without the lock: every write replaces the file whole.
	worker-stop.py reads it so a worker run never ends while one of its subagents is held."""
	stateDir = hookonly.stateDir(root, "budget")
	if not os.path.isdir(stateDir):
		return []
	now = clock.now().timestamp()
	waits = []
	for name in sorted(os.listdir(stateDir)):
		if not name.endswith(".json"):
			continue
		try:
			state = readState(os.path.join(stateDir, name))
			live = liveWait(state, now)
		except (OSError, ValueError, KeyError, TypeError, AttributeError):
			continue
		if live is not None:
			held, limit = live
			waits.append({"agent_id": name[: -len(".json")], "agent_type": state.get("agent_type") or "",
				"what": state["hook_wait"].get("what") or "", "held_seconds": max(0.0, held), "max_seconds": limit})
	return waits


def liveWait(state, now):
	"""(held_seconds, max_seconds) of the state's "hook_wait" mark while it still holds the agent, else None: a mark
	past its max_seconds (a hook Claude Code cancelled) or without one holds nothing (activeWaits' rule). Raises on
	a malformed mark (the callers decide)."""
	mark = state.get("hook_wait")
	if mark is None:
		return None
	held, limit = now - float(mark["since"]), float(mark.get("max_seconds") or 0)
	return (held, limit) if 0 < limit and held <= limit else None


def openRounds(root, headroom):
	"""The rounds of this checkout that can still make tool calls: a state file (SubagentStart wrote it, SubagentStop
	has not removed it) whose clock is below its budget minutes x headroom, the point from which subagent_budget.py
	denies the agent's every tool call but its hand-back. So a round a killed agent left (no SubagentStop) stops
	counting there, long before removeStaleStates' 7 days. A round a gate still holds (liveWait: the same live hold
	activeWaits reports) stays open whatever its clock says: excludeWait shifts "started" only once the gate lets
	go, and a denied hand-back sends the agent back to work. [{"agent_id", "agent_type", "minutes_ago", "path"}]; a
	file that can't be read, or lacks "started" or "minutes", comes back with "unreadable": <error> (the caller
	decides). An error state (writeErrorState: every tool call denied) is no open round; pending-*.json are dispatch
	hand-overs, not rounds. Read without the lock: every write replaces the file whole. dispatch_guard.py reads it."""
	stateDir = hookonly.stateDir(root, "budget")
	if not os.path.isdir(stateDir):
		return []
	now = clock.now().timestamp()
	rounds = []
	for name in sorted(os.listdir(stateDir)):
		if not name.endswith(".json") or name.startswith("pending-"):
			continue
		path = os.path.join(stateDir, name)
		entry = {"agent_id": name[: -len(".json")], "agent_type": "", "path": path}
		try:
			state = readState(path)
			if "error" in state:
				continue
			entry["agent_type"] = state.get("agent_type") or ""
			minutesAgo = (now - float(state["started"])) / 60
			limit = float(state["minutes"]) * headroom
			held = liveWait(state, now) is not None
		except FileNotFoundError:
			continue  # removed by its SubagentStop since the listing
		except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
			rounds.append({**entry, "unreadable": f"{type(error).__name__}: {error}"})
			continue
		if minutesAgo < limit or held:
			rounds.append({**entry, "minutes_ago": minutesAgo})
	return rounds


def releaseOrphanWait(root, agentId, ended=False, now=None):
	"""Settle a wait mark its gate never cleared, as excludeWait would have; returns the seconds excluded.

	A gate clears its mark in a finally, but Claude Code cancels a hook that reaches its timeout and
	discards its output (code.claude.com/docs/en/hooks, Timeouts; how it ends the process isn't
	documented), so the finally may never run: the wait stays on the agent's clock and no HookWait is
	logged. subagent_budget.py calls this at SubagentStop (ended: any mark left is such a wait, since the
	agent can't stop while held) and before each tool call (a mark older than its max_seconds, the hook's
	timeout; a younger one may belong to a hook still holding a parallel call). The wait counts from its
	mark to now, at most max_seconds, and its event is dated at the mark, inside the round's
	started..stopped that cost-history.py matches it to."""
	if not agentId:
		return 0.0
	now = clock.now().timestamp() if now is None else now
	with locked(root, agentId):
		try:
			mark = readState(statePath(root, agentId)).get("hook_wait")
			since, limit = float(mark["since"]), float(mark.get("max_seconds") or 0)
		except (OSError, ValueError, KeyError, TypeError, AttributeError):
			return 0.0
		held = max(0.0, now - since)
		if not ended and (not limit or held <= limit):
			return 0.0
		seconds = min(held, limit) if limit else held
		excludeLocked(root, agentId, seconds, since)
	return seconds
