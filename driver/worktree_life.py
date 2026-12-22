"""The steps of a topic's worktree life that the minor-fix graph adds around its own nodes (create to finish): the plan step,
the flow-mode step, the merge-stage wrappers, the order of the conflict roles and the PR wait. The git work stays in the nodes
that already do it (create_worktree_node, merge_origin_node, local_merge_node, finish_worktree_node); these steps read files,
set state and wait for the person. None of them passes a check on its own.

planNode (makePlanNode): copies the topic's plan from the main checkout (<main>/plans/topics/<topic>.md) into the new worktree's
plans/<topic>.md, then sets verify_planned and verifier_planned from the main checkout's real-data spec (<main>/plans/verify/<topic>.json):
no spec gives False and False; a spec gives verify_planned True, and verifier_planned True only when the spec has a set
verifier section (the merge checks' own reading of the spec). A plan or spec that cannot be read is an error (plan_status
error, the flags are not set), so the flow judge sees it and the merge checks never see a guessed value.

modeNode (makeModeNode): writes flow_mode from the flow-mode reader ("local", "pr" or ""). A read error or no mode is "" with a
reason, so no route guesses a mode.

mergeOriginStage, conflictStage, mergeCompleteStage: wrap the merge nodes. merge_stage is True while a merge is in progress
(the conflict left MERGE_HEAD) and False once merge_complete merged it; merge_attempt counts the conflict rounds (their evidence
is kept apart); merge_pending is the conflicted roles still to run, in order (developer, then qa).

mergedHeadStage: a merge that moved HEAD (merged) sets merge_rerun_due (the committed-head gate and the review are owed) and counts
the move in merge_rerun_count; an up-to-date merge sets nothing.

conflictNext: moves the next role of merge_pending into merge_next ("" when none is left).

prWaitNode: the PR-mode wait. It interrupts until the person answers. An answer that matches driver_pr_merged_pattern (a whole,
case-insensitive match) sets merge_status merged; any other answer sets refused, which the graph judges.
"""

import hashlib
import json
import os
import re

from langgraph.types import interrupt

from driver import config, git, merge_origin_node, plan_branch

PLAN_OK = "ok"
PLAN_ERROR = "error"
REFUSED = "refused"


class PlanError(Exception):
	"""The plan cannot be copied, or the topic's real-data spec cannot be read."""


def specPath(mainDir, topic):
	return os.path.join(mainDir, config.driverValue("driver_verify_spec_dir"), f"{topic}.json")


def copyPlan(mainDir, cwd, topic, epicPlan=None):
	"""Deliver the approved Epic text or the standalone topic file to the same fingerprinted worktree path."""
	directory = config.driverValue("driver_create_worktree_plan_dir")
	name = f"{topic}.md"
	source = plan_branch.planFileOf(mainDir, topic)
	if epicPlan is None and not os.path.isfile(source):
		raise PlanError(f"{config.driverValue('driver_plan_source_reason')}: {source} is missing")
	try:
		if epicPlan is None:
			with open(source, "rb") as handle:
				text = handle.read()
		else:
			text = epicPlan.encode("utf-8")
		destination = os.path.join(cwd, directory, name)
		if os.path.realpath(destination) != os.path.join(os.path.realpath(cwd), directory, name):
			raise PlanError(f"refusing a redirected worktree plan: {destination}")
		os.makedirs(os.path.join(cwd, directory), exist_ok=True)
		with open(destination, "wb") as handle:
			handle.write(text)
	except OSError as error:
		raise PlanError(f"{config.driverValue('driver_plan_setup_reason')}: copy of {source}: {error}") from error
	return os.path.join(directory, name), hashlib.sha256(text).hexdigest()


def plannedFlags(mainDir, topic):
	"""(verify_planned, verifier_planned) from the main checkout's spec: (False, False) when there is no spec."""
	path = specPath(mainDir, topic)
	if not os.path.lexists(path):
		return False, False
	try:
		with open(path, encoding="utf-8") as handle:
			spec = json.load(handle)
	except (OSError, ValueError) as error:
		raise PlanError(f"{config.driverValue('driver_plan_setup_reason')}: {path}: {error}") from error
	if not isinstance(spec, dict):
		raise PlanError(f"{config.driverValue('driver_plan_setup_reason')}: {path} is not a JSON object")
	return True, bool(spec.get(config.driverValue("driver_verifier_section_key")))


def makePlanNode(epicPlan=None):
	"""The plan node: writes plan_status (ok or error), verify_planned, verifier_planned and message."""

	def node(state):
		try:
			plan, fingerprint = copyPlan(state["main_dir"], state["cwd"], state["topic"], epicPlan)
			verify, verifier = plannedFlags(state["main_dir"], state["topic"])
		except PlanError as error:
			return {"plan_status": PLAN_ERROR, "message": str(error)}
		return {"plan_status": PLAN_OK, "plan": plan, "protected_plan": os.path.join(state["cwd"], plan),
			"plan_fingerprint": fingerprint, "verify_planned": verify, "verifier_planned": verifier, "message": ""}

	return node


def makeModeNode(flowModeOf):
	"""The flow-mode node: flow_mode is the reader's value, or "" with the reason when the reader fails or gives none."""

	def node(state):
		try:
			mode = flowModeOf(state["cwd"])
		except git.GitError as error:
			return {"flow_mode": "", "message": f"{config.driverValue('driver_flow_mode_reason')}: {error}"}
		if not mode:
			return {"flow_mode": "", "message": config.driverValue("driver_flow_mode_reason")}
		return {"flow_mode": mode, "message": ""}

	return node


def mergeOriginStage(node):
	"""merge_origin with merge_stage set when its merge stopped with conflicts (MERGE_HEAD stays)."""

	def stage(state):
		from driver.nodes import planFingerprintError
		error = planFingerprintError(state)
		if error:
			return {"merge_status": merge_origin_node.ERROR, "message": error}
		update = node(state)
		if update.get("merge_status") == merge_origin_node.CONFLICT:
			return {**update, "merge_stage": True}
		return update

	return stage


def conflictStage(node):
	"""conflict_route with the conflict round: merge_stage stays True whatever the route (the merge is still in progress),
	merge_attempt counts the round, merge_pending lists the routed roles, and the message names the conflicted files."""

	def stage(state):
		update = node(state)
		route = update.get("merge_route") or {}
		roles = list(route.get("roles") or [])
		message = update.get("message", "")
		if roles:
			files = ", ".join(one["path"] for one in state.get("merge_conflicts") or [])
			message = config.driverValue("driver_merge_conflict_resolve_text").format(files=files)
		return {**update, "merge_stage": True, "merge_attempt": state.get("merge_attempt", 0) + 1,
			"merge_pending": roles, "merge_next": "", "message": message}

	return stage


def mergeCompleteStage(node):
	"""merge_complete with merge_stage cleared once the merge is complete; a failed completion keeps the merge stage."""

	def stage(state):
		from driver.nodes import planFingerprintError
		error = planFingerprintError(state)
		if error:
			return {"merge_status": merge_origin_node.ERROR, "message": error}
		update = node(state)
		if update.get("merge_status") == merge_origin_node.MERGED:
			return {**update, "merge_stage": False}
		return update

	return stage


def mergedHeadStage(node):
	"""A merge that moved HEAD (merged, from merge_origin or merge_complete) owes the committed-head gate and the review before
	the flow mode: merge_rerun_due is set and merge_rerun_count counts the moves of the run. An up-to-date merge moved nothing
	and owes nothing, so it leaves both keys as they are."""

	def stage(state):
		update = node(state)
		if update.get("merge_status") == merge_origin_node.MERGED:
			return {**update, "merge_rerun_due": True, "merge_rerun_count": state.get("merge_rerun_count", 0) + 1}
		return update

	return stage


def conflictNext(state):
	"""Moves the first pending conflicted role into merge_next; "" when none is left (the gates run next)."""
	pending = list(state.get("merge_pending") or [])
	if not pending:
		return {"merge_next": "", "merge_pending": []}
	return {"merge_next": pending[0], "merge_pending": pending[1:]}


def isMergedAnswer(decision):
	pattern = config.driverValue("driver_pr_merged_pattern")
	return isinstance(decision, str) and re.fullmatch(pattern, decision, re.IGNORECASE) is not None


def prWaitNode(state):
	"""The PR wait: interrupts until the person answers. A merged answer sets merge_status merged (finish_worktree's own check
	then decides the removal); any other answer sets refused and is judged."""
	from driver.nodes import planFingerprintError
	error = planFingerprintError(state)
	if error:
		return {"merge_status": merge_origin_node.ERROR, "message": error}
	decision = interrupt({"kind": config.driverValue("driver_pr_wait_kind"), "run": state.get("run"),
		"message": config.driverValue("driver_pr_wait_text")})
	if isMergedAnswer(decision):
		return {"merge_status": merge_origin_node.MERGED, "decision": decision, "message": ""}
	return {"merge_status": REFUSED, "decision": decision, "message": config.driverValue("driver_pr_not_merged_reason")}
