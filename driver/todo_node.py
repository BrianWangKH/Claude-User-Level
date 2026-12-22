"""The todo node of the minor-fix graph: after a finished topic (finish_worktree removed its worktree), the items the flow
judge confirmed as todo (followup_items with decision todo) are appended to <main>/plans/todo.md, and only then the topic's
plan <main>/plans/topics/<topic>.md is deleted (driver_topic_plan_dir, plan_branch.planFileOf).

Idempotent on resume: a line already in the todo file is not appended again, and a plan that is already gone is not an error.
A failed append deletes nothing (the plan stays). Outcomes (todo_status): written, or error (the reason is the message).
The node never runs on a finish that did not remove the worktree (the graph routes only a removal here).
"""

import os

from driver import config, plan_branch

WRITTEN = "written"
ERROR = "error"
TODO = "todo"


class TodoError(Exception):
	"""The topic, the main checkout or a path is missing, so nothing is written or deleted."""


def todoPathOf(mainDir):
	return os.path.join(mainDir, config.driverValue("driver_main_plans_dir"), config.driverValue("driver_todo_file_name"))


def planPathOf(mainDir, topic):
	return plan_branch.planFileOf(mainDir, topic)


def linesOf(items, topic):
	"""The todo lines of the items the judge confirmed as todo, in order, each line once."""
	template = config.driverValue("driver_todo_entry_template")
	lines = []
	for item in items:
		if item.get("decision") != TODO:
			continue
		line = template.format(topic=topic, date=item["date"], text=item["text"])
		if line not in lines:
			lines.append(line)
	return lines


def overruledItemOf(finding, reasons, number, date):
	"""One note of a findings review the flow judge overruled (none or todo): the finding's text and the judge's reasons, as a
	followup item with decision todo. Its key carries the review's number, so each round's note stays (the items accumulate)."""
	kind = config.driverValue("driver_overruled_kind")
	reason = "; ".join(reasons) or config.driverValue("driver_overruled_no_reason_text")
	text = config.driverValue("driver_overruled_note_text").format(finding=finding, reason=reason)
	return {"key": f"{kind}:{number}", "review": str(number), "id": "", "kind": kind, "body": finding, "decision": TODO,
		"text": text, "date": date}


def overruledTextOf(items):
	"""The notes of the findings the flow judge overruled (kind driver_overruled_kind), one line each: the run's final message
	names them so the person sees them when the run ends (they are also written with the todo items)."""
	kind = config.driverValue("driver_overruled_kind")
	return "\n".join(item["text"] for item in items if item.get("kind") == kind)


def appendLines(path, lines):
	"""Appends the lines the file does not hold yet, creating the file with its heading first. No line to record means no
	write at all: the file is not created. Raises OSError on a failed write."""
	if not lines:
		return
	existing = ""
	if os.path.exists(path):
		with open(path, encoding="utf-8") as handle:
			existing = handle.read()
	new = [line for line in lines if line not in existing.splitlines()]
	if not new:
		return
	fresh = not existing  # a missing or empty file gets its heading
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "a", encoding="utf-8") as handle:
		if fresh:
			handle.write(config.driverValue("driver_todo_file_heading") + "\n")
		elif not existing.endswith("\n"):
			handle.write("\n")
		for line in new:
			handle.write(line + "\n")


def _removeConsumedPlan(mainDir, topic):
	plan = planPathOf(mainDir, topic)
	if os.path.lexists(plan):
		os.remove(plan)


def makeTodoNode(*, removePlan=True):
	"""The todo node: appends the confirmed todo items, then deletes the main plan only when this run consumed it. Writes todo_status and message."""

	def node(state):
		topic = state.get("topic") or state.get("branch")
		mainDir = state.get("main_dir")
		try:
			if not isinstance(topic, str) or not topic.strip() or not isinstance(mainDir, str) or not mainDir.strip():
				raise TodoError("no topic (or branch) or main_dir in the state")
			appendLines(todoPathOf(mainDir), linesOf(state.get("followup_items") or [], topic))
			if removePlan:
				_removeConsumedPlan(mainDir, topic)
		except (OSError, TodoError) as error:
			return {"todo_status": ERROR, "message": f"{config.driverValue('driver_todo_write_reason')}: {error}"}
		return {"todo_status": WRITTEN, "message": overruledTextOf(state.get("followup_items") or [])}

	return node
