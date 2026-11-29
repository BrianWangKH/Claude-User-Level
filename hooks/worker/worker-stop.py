#!/usr/bin/env python3
"""Stop hook: a headless worker turn must end on a STATUS or PHASE line, and never while work runs.

Active only in a worker run (CLAUDE_WORKER_MINUTES set by run-worker.sh) and not during the wrapper's
own /compact calls (CLAUDE_WORKER_COMPACT set).

- Background commands or monitors in flight (Stop input `background_tasks` entries without an
  agent_type): a turn whose first line is `STATUS:` or `PHASE:` is blocked, because the wrapper would end
  or compact the run under it; `claude -p` gives one more turn with their outcome. A turn without one is
  a pause and may stop.
- Background subagents (entries with an agent_type) don't hold the ending unless a gate holds one (next item):
  a STATUS line must not be blocked
  under one. The wrapper bounds the wait for them after the
  final STATUS turn instead (run_ending.py, run-steps.py watch). A turn without a STATUS line while one runs is
  a pause: its hand-back starts the next turn. An entry for a subagent is taken to carry agent_type;
  an entry without it is treated as a command.
- A background subagent held by a gate (budget_state.activeWaits: a hook_wait mark still within the gate's own
  max_seconds, e.g. the mutation scan holding a code-reviewer's hand-back for up to its limit): a STATUS or
  PHASE turn is blocked, like one under a command. Otherwise the orchestrator, which can't see the hold from its
  sandbox, would read the silence as a hung hand-back and end the run; the wrapper ends the claude call after
  ending_idle_max_seconds and the held gate and its scan die with it, so every resume would start the scan over.
  Past the mark's limit nothing is held here: the gate's own fail-closed outcome reaches the reviewer.
- Nothing in flight: the first non-empty line of `last_assistant_message` must be
  `STATUS: done|needs-decision|blocked` or `PHASE: tests-done|dev-done`. Otherwise the stop is blocked
  once with the format; on the retry (`stop_hook_active`) it lets the turn end, and the planning
  session treats the missing line as blocked.
Every Stop it sees is recorded for the run (run_ending.recordTurn: final only when the turn ends on a
STATUS line and is let through; a PHASE turn is a mid-run phase end, never final), which the wrapper's
watcher reads.
Fails open on its own errors: no decision, or no record (then claude's own background wait applies); holds that
can't be read count as none (the rule before the hold check).
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookonly  # noqa: E402
import run_ending  # noqa: E402
import runstate  # noqa: E402
import budget_state  # noqa: E402

# The STATUS value in either case (hooks/RULES.md R2: workers write the upper-case enum); the key stays STATUS.
ENDING = re.compile(r"^(STATUS: (?i:done|needs-decision|blocked)|PHASE: (tests-done|dev-done))\b")
FORMAT = ("This is a headless worker run: your last message must start with exactly one line "
	"`STATUS: done`, `STATUS: needs-decision` or `STATUS: blocked` (or `PHASE: tests-done` / "
	"`PHASE: dev-done` at a test-first phase boundary), then, in the user's preferred language: the questions with "
	"a recommendation each, or each blocked operation with its full message; what was done; the next step. "
	"Send that message now.")
IN_FLIGHT = ("{n} background task(s) still running ({what}). Don't end the run or the phase under them: "
	"end your turn without a STATUS or PHASE line and wait for the completion notification, then report. Only a task "
	"that won't end by itself (a server, `tail -f`, a persistent monitor) may be stopped: stop it with TaskStop (load "
	"it with ToolSearch when it isn't loaded), then report, naming what you stopped; a task that takes longer than you "
	"expected is not one: wait for it. A test, build, verification or gate run you stopped did not pass: after "
	"stopping one, never end on `STATUS: DONE` or a `PHASE:` line; the only ending left is `STATUS: BLOCKED`, naming "
	"it. If stopping it fails, say so in a turn without a STATUS or PHASE line.")
HELD = ("{who} is held by a gate, not hung: {what} for {held} min of its {limit} min limit; its hand-back "
	"comes when the gate is done. Don't end the run or the phase under it: end your turn without a STATUS or PHASE "
	"line and wait for its report. Don't SendMessage it again and don't dispatch another agent meanwhile.")
BACKGROUND_FIELDS = ("type", "agent_type", "description")


def heldReason(holds):
	"""HELD for the gate holds (budget_state.activeWaits entries), each named once."""
	who = ", ".join(f"{h['agent_type'] or 'agent'} {h['agent_id']}" for h in holds)
	what = ", ".join(sorted({h["what"] or "a gate" for h in holds}))
	held = max(h["held_seconds"] for h in holds) / 60
	limit = min(h["max_seconds"] for h in holds) / 60
	return HELD.format(who=who, what=what, held=f"{held:.0f}", limit=f"{limit:g}")


def decide(data, holds=()):
	"""(the block reason or None, whether the turn ends the run on its STATUS line: the final turn). holds: the
	gates holding an agent of this checkout now (budget_state.activeWaits); they count only under a background
	subagent."""
	lines = [l.strip() for l in (data.get("last_assistant_message") or "").splitlines() if l.strip()]
	first = lines[0] if lines else ""
	ending = bool(ENDING.match(first))
	tasks = data.get("background_tasks") or []
	commands = [t for t in tasks if not t.get("agent_type")]
	if commands:
		if ending:
			what = ", ".join(t.get("description") or t.get("type") or "?" for t in commands)
			return IN_FLIGHT.format(n=len(commands), what=what[:300]), False
		return None, False
	if ending and tasks and holds:
		return heldReason(holds), False
	if not ending and not (tasks or data.get("stop_hook_active")):
		return FORMAT, False
	return None, ending and run_ending.isStatusText(first)


def recordTurn(data, final):
	"""The Stop for the newest started run of this checkout (runstate.current); nothing without one."""
	root = hookonly.projectRoot(data)
	found = runstate.current(root)
	if found is None:
		return
	background = [{k: t.get(k) for k in BACKGROUND_FIELDS} for t in data.get("background_tasks") or []]
	run_ending.recordTurn(root, found["run"], final=final, message=data.get("last_assistant_message") or "",
		sessionId=data.get("session_id"), background=background)


def holdsOf(data):
	"""The gate holds of this checkout (budget_state.activeWaits), read only under a background subagent; none
	when they can't be read (told on stderr)."""
	if not any(t.get("agent_type") for t in data.get("background_tasks") or []):
		return []
	try:
		return budget_state.activeWaits(hookonly.projectRoot(data))
	except Exception as error:
		print(f"worker-stop: gate holds not read (counted as none): {error}", file=sys.stderr)
		return []


def main():
	if not os.environ.get("CLAUDE_WORKER_MINUTES") or os.environ.get("CLAUDE_WORKER_COMPACT"):
		return
	data = json.load(sys.stdin)
	reason, final = decide(data, holdsOf(data))
	try:
		recordTurn(data, final)
	except Exception as error:
		print(f"worker-stop: turn not recorded (the wait after it stays claude's own): {error}", file=sys.stderr)
	if reason:
		print(json.dumps({"decision": "block", "reason": f"worker-stop: {reason}"}))


if __name__ == "__main__":
	try:
		main()
	except Exception as error:
		print(f"worker-stop error (not checked): {error}", file=sys.stderr)
	sys.exit(0)
