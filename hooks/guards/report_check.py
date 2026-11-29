"""PreToolUse(SubagentHandback) [the report-schema roles]: the report must start with its header.

The header (report-schema.json, parsed by report_schema.py) is what the hooks read: flow-next.py decides the
next step from it, checkpoint_status.py and agent_guard.py read STATUS and VERDICT. A hand-back whose header
is missing or invalid is denied with the problems and the role's template, so the same agent fixes it at
once (the mechanism crap-gate uses for the developer). After `max_denials` denials of one agent the hand-back
goes through (a stderr note): the orchestrator then can't read it either and stops for the person, instead of
the agent looping. Roles outside the schema and the main session are ignored. It is the first step of
hook-entry.py's `handback` entry: a hand-back it denies never reaches crap-gate or mutation.

SubagentStop [code-reviewer] (onSubagentStop, the last step of hook-entry.py's `stop` entry): a reviewer that ends
without a delivered report leaves nothing to read and no verdict (agent_guard.py records NONE). When it handed no
report back at this HEAD (agent_guard.handedBack) and its closing text has no valid header either, the stop is
blocked with the same problems and template, asking for the hand-back. The denials share the hand-back's count and
limit, then the stop goes through (a stderr note). It is the last step so the mutation gate's block at the same
stop, which carries the survivors, is the reason the reviewer reads (hook-entry.py keeps the first block); a
denial counted here is then not shown, so that stop leaves one fewer. Outside a git checkout nothing is held:
agent_guard.py records no hand-back there, so a delivered report could not be told from none.

Reads: the hook input, report-schema.json, report-check/<agent_id>.json; at SubagentStop also HEAD and reviews.jsonl.
Writes: report-check/<agent_id>.json (the denial count).
Output: check(data) returns the PreToolUse deny, or None; onSubagentStop(data) the SubagentStop block, or None.
Fails: closed at the hand-back — an exception denies it (hook-entry.py); open at SubagentStop (recorded, the
reviewer ends; agent_guard.py's verdict is then NONE, which merges nothing).
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import agent_guard
import hookio
import hookonly
import report_schema

STOP_ROLE = agent_guard.REVIEWER


def check(data):
	role, agentId = data.get("agent_type"), data.get("agent_id")
	if data.get("tool_name") != "SubagentHandback" or not role or not agentId:
		return None
	schema = report_schema.load()
	if role not in schema["roles"]:
		return None
	message = (data.get("tool_input") or {}).get("message")
	problems = report_schema.check(role, message if isinstance(message, str) else "", schema)
	if denied(data, schema, problems) is None:
		return None
	reason = ("report-check: your report must start with these header lines, one per line, before anything "
		f"else (the hooks read only them):\n\n{report_schema.template(role, schema)}\n\nProblems: "
		+ "; ".join(problems) + "\nThen hand back your full report again, the header first.")
	return hookio.refuse("PreToolUse", reason)


def denied(data, schema, problems):
	"""Counts one denial of this agent for problems and returns the count; None when there is nothing to deny:
	no problems (the count is reset) or the agent already used max_denials (a stderr note)."""
	role, agentId = data.get("agent_type"), data.get("agent_id")
	directory = hookonly.stateDir(hookonly.projectRoot(data), "report-check")
	counter = os.path.join(directory, f"{agentId}.json")
	if not problems:
		if os.path.exists(counter):
			os.remove(counter)
		return None
	try:
		with open(counter, encoding="utf-8") as f:
			count = json.load(f)["denials"]
	except (OSError, ValueError, KeyError):
		count = 0
	if count >= int(schema.get("max_denials", 2)):
		print(f"report-check: {role} {agentId} still lacks a valid header after {count} denials; let through: "
			+ "; ".join(problems), file=sys.stderr)
		return None
	os.makedirs(directory, exist_ok=True)
	with open(counter, "w", encoding="utf-8") as f:
		json.dump({"denials": count + 1}, f)
	return count + 1


def onSubagentStop(data):
	"""The block for a reviewer ending without a delivered report (module doc), or None."""
	role, agentId = data.get("agent_type"), data.get("agent_id")
	if role != STOP_ROLE or not agentId:
		return None
	root = hookonly.gitRoot(data)
	if not root:
		return None
	head = agent_guard.git(root, "rev-parse", "-q", "--verify", "HEAD", check=False).strip()
	if agent_guard.handedBack(root, agentId, head):
		return None
	schema = report_schema.load()
	closing = data.get("last_assistant_message")
	problems = report_schema.check(role, closing if isinstance(closing, str) else "", schema)
	if denied(data, schema, problems) is None:
		return None
	reason = ("report-check: you are ending without a delivered report, so nothing of this review can be read and "
		"no verdict is recorded. Hand your full report back with the SubagentHandback tool; it must start with "
		f"these header lines, one per line, before anything else (the hooks read only them):\n\n"
		f"{report_schema.template(role, schema)}\n\nProblems with your closing text: " + "; ".join(problems))
	return hookio.refuse("SubagentStop", reason)

