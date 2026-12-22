"""Run reviewed Feature requests serially on a checked-out local Epic branch."""

import hashlib
import json
import os
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from driver import config, epic_flow, feature_flow, flow_judge_node, git, merge_git, minor_fix_run, nodes, plan_branch, spec_reviewer_node
from driver.budgets import roleBudgets
from driver.run_status import validateRunId
from driver.minor_fix import streamChild


class EpicRun(TypedDict, total=False):
	flow_judge_outcome: str
	epic: bool
	topic: str
	run: str
	cwd: str
	plan: str
	plan_fingerprint: str
	target: str
	tip: str
	plans: dict[str, str]
	completed: dict[str, str]
	decisions: list[str]
	findings: str
	message: str
	revisions: int
	questions: int
	acceptance: str
	current: str
	child_run: str
	checked_head: str
	merge_commit: str
	outcome: str
	role_budgets: dict[str, float]


def integrationTip(state):
	main, target = state["cwd"], state["target"]
	if not target.startswith("epic/") or git.git(main, "symbolic-ref", "HEAD").strip() != "refs/heads/" + target:
		raise ValueError("Check out the requested epic/ branch in the main checkout")
	if git.flowModeOf(main) != config.driverValue("driver_local_merge_flow_mode"):
		raise ValueError("Epic tasks require local integration")
	error = nodes.planFingerprintError({**state, "protected_plan": os.path.join(main, state["plan"])})
	if error:
		raise ValueError(error)
	return git.git(main, "rev-parse", "HEAD").strip()


def start(state):
	validateRunId(state["run"])
	if not state.get("plan_fingerprint"):
		raise ValueError("Epic planning requires the request fingerprint")
	return {"tip": integrationTip(state), "completed": {}, "outcome": "planning"}


def nextTask(state):
	requireTip(state)
	topic = next(topic for topic in state["plans"] if topic not in state["completed"])
	child = hashlib.sha256(f"{state['run']}:{topic}".encode()).hexdigest()[:16]
	return {"current": topic, "child_run": validateRunId(f"{topic}-{child}"), "outcome": "implementing"}


def mergeInto(state):
	"""Never let a changed worktree target redirect a task to another branch."""
	def merge(worktree, main, recorded, head, topic, run=None):
		if recorded != state["target"] or main != state["cwd"] or topic != state["current"]:
			raise ValueError("Task merge target differs from the Epic branch")
		integrationTip(state)
		return merge_git.runMerge(worktree, main, recorded, head, topic, run=run, expectedBase=state["tip"])
	return merge


def featureNode(runner, evidenceDir, options, trackChildren):
	def run(state):
		budgets = state["role_budgets"]
		topic, target = state["current"], state["target"]
		plan = state["plans"][topic]
		branch = plan_branch.branchOf(plan, topic)
		path = minor_fix_run.planPath(topic)
		directory = os.path.join(evidenceDir, state["child_run"])
		childOptions = dict(options)
		if "coverageScanner" not in childOptions:
			childOptions["coverageScanner"] = minor_fix_run.coverageScannerFor(directory)
		child = feature_flow.buildFeatureFlow(adapter=runner, evidenceDir=directory,
			checkpointer=None, budgets=budgets, epicPlan=plan, localRunner=mergeInto(state), **childOptions)
		data = {"run": state["child_run"], "cwd": state["cwd"], "main_dir": state["cwd"],
			"topic": topic, "branch": branch, "target": target, "plan": path, "test_plan": path,
			"role_budgets": budgets, "failed_rounds": 0}
		if trackChildren:
			from driver.epic_report import runFeature
			result = runFeature(child, data, state["run"])
		else:
			result = child.invoke(data)
		if (not minor_fix_run.finishedOk(result, ()) or result.get("target") != target
				or result.get("merge_status") != "merged" or result.get("branch") != branch):
			raise ValueError(f"Feature {topic} has no completed merge into {target}")
		return {"checked_head": result["checked_head"], "merge_commit": result["merge_commit"]}
	return run


def confirmMerge(state):
	"""Only a two-parent merge of this exact base and the gated child tip advances the cursor."""
	tip = integrationTip(state)
	parents = git.git(state["cwd"], "rev-list", "--parents", "-1", tip).split()
	if parents != [state["merge_commit"], state["tip"], state["checked_head"]]:
		raise ValueError("Epic history does not match the reported merge and checked Feature head")
	completed = {**state["completed"], state["current"]: tip}
	done = completed.keys() == state["plans"].keys()
	return {"tip": tip, "completed": completed, "outcome": "awaiting-acceptance" if done else "next"}


def requireTip(state):
	if integrationTip(state) != state["tip"]:
		raise ValueError("Epic target moved outside the verified task sequence")


def planningNode(runner, evidenceDir):
	def plan(state):
		requireTip(state)
		completed = state["completed"]
		context = {key: state[key] for key in ("run", "cwd", "plan", "plan_fingerprint")}
		context.update(decisions=state.get("decisions", []), findings=state.get("findings", ""))
		planning = epic_flow.buildPlanningGraph(runner, os.path.join(evidenceDir, "planning", state["tip"]),
			None, completedTopics=completed, budgets=state["role_budgets"])
		result = streamChild(planning, context)
		if result.get("outcome") != "approved" or not result.get("plans"):
			raise ValueError("Epic planning did not approve a task batch")
		return {"plans": {**state.get("plans", {}), **result["plans"]}, "decisions": result.get("decisions", []),
			"outcome": "next", "acceptance": "", "message": ""}
	return plan


def requireReviewTree(state):
	requireTip(state)
	if git.git(state["cwd"], "status", "--porcelain", "--untracked-files=no").strip():
		raise ValueError("Epic acceptance requires tracked files to match the reviewed commit")


def acceptancePrompt(state):
	context = {key: state.get(key) for key in ("tip", "completed", "plans", "decisions", "findings")}
	return f"Final acceptance: read {state['plan']} and inspect the integrated code.\n" + json.dumps(context, ensure_ascii=False)


def acceptanceNode(runner, evidenceDir):
	def identity(state):
		return {"context_sha256": hashlib.sha256(acceptancePrompt(state).encode()).hexdigest()}

	def review(state):
		requireReviewTree(state)
		role = "epic-reviewer"
		check = nodes.roleNode(role, runner, os.path.join(evidenceDir, "acceptance"), state["role_budgets"][role],
			acceptancePrompt, identityOf=identity, resumeCheckpoints=True)
		update = check({**state, "protected_plan": os.path.join(state["cwd"], state["plan"])})
		requireReviewTree(state)
		report = update.get("report", {})
		outcome, reason = spec_reviewer_node.verdictOf(report, role)
		if outcome == "approved":
			return {"outcome": "awaiting-approval", "acceptance": report.get("BODY", ""),
				"message": f"Approve {state['target']} at {state['tip']} with APPROVE or reply REVISE followed by the required changes.\n"
					+ report.get("BODY", "")}
		if outcome == "questions":
			return {"outcome": "questions", "message": reason}
		if outcome == "findings":
			return revision(state, reason)
		return {"outcome": "needs-decision", "message": update.get("message") or reason}
	return review


def acceptanceQuestions(runner, evidenceDir):
	def run(state):
		requireReviewTree(state)
		count = state.get("questions", 0)
		if count >= config.homeValue("budget", "flow_review_rounds_max"):
			return {"outcome": "needs-decision"}
		judge = flow_judge_node.flowJudgeNode(runner, os.path.join(evidenceDir, "questions", state["tip"]),
			state["role_budgets"]["flow-judge"])
		update = epic_flow.decisionNode(judge)({**state, "planning_rounds": count + 1,
			"protected_plan": os.path.join(state["cwd"], state["plan"])})
		if update["outcome"] == "needs-decision":
			return {key: update[key] for key in ("outcome", "message", "flow_judge_outcome")}
		return {**update, "outcome": "retry", "questions": count + 1}
	return run


def revision(state, findings):
	count = state.get("revisions", 0)
	if count >= config.homeValue("budget", "flow_review_rounds_max"):
		return {"outcome": "needs-decision", "message": "Epic revision limit reached. " + findings}
	return {"outcome": "revise", "findings": findings, "revisions": count + 1}


def humanDecision(state):
	requireReviewTree(state)
	answer = nodes.interruptNode("needs-decision")(state)["decision"]
	requireReviewTree(state)
	if not isinstance(answer, str) or not answer.strip():
		return {}
	if state["outcome"] == "awaiting-approval":
		if answer.strip() == "APPROVE":
			return {"outcome": "accepted", "message": ""}
		keyword, _, changes = answer.strip().partition(" ")
		if keyword != "REVISE" or not changes.strip():
			return {}
		return {**revision({**state, "revisions": 0}, changes), "decisions": [*state["decisions"], "User: " + changes]}
	update = epic_flow.recordDecision(state, "User", answer)
	return {**update, "outcome": "retry", "revisions": 0, "questions": 0}


def buildEpicFlow(runner, evidenceDir, checkpointer, *, budgets=None, trackChildren=False, **featureOptions):
	"""The parent owns checkpoints. Each nested invocation gets its own LangGraph namespace."""
	values = roleBudgets(budgets)

	def begin(state):
		return {**start(state), "epic": True, "role_budgets": values}

	graph = StateGraph(EpicRun)
	graph.add_node("start", begin)
	graph.add_node("planning", planningNode(runner, evidenceDir))
	graph.add_node("acceptance", acceptanceNode(runner, evidenceDir))
	graph.add_node("human_decision", humanDecision)
	graph.add_node("acceptance_questions", acceptanceQuestions(runner, evidenceDir))
	graph.add_node("select_task", nextTask)
	graph.add_node("feature", featureNode(runner, evidenceDir, featureOptions, trackChildren))
	graph.add_node("confirm_merge", confirmMerge)
	graph.add_edge(START, "start")
	graph.add_edge("start", "planning")
	graph.add_edge("planning", "select_task")
	graph.add_edge("select_task", "feature")
	graph.add_edge("feature", "confirm_merge")
	graph.add_conditional_edges("confirm_merge", lambda state: state["outcome"],
		{"next": "select_task", "awaiting-acceptance": "acceptance"})
	graph.add_conditional_edges("acceptance", lambda state: state["outcome"],
		{"revise": "planning", "needs-decision": "human_decision", "awaiting-approval": "human_decision",
			"questions": "acceptance_questions"})
	graph.add_conditional_edges("acceptance_questions", lambda state: state["outcome"],
		{"retry": "acceptance", "needs-decision": "human_decision"})
	graph.add_conditional_edges("human_decision", lambda state: state["outcome"],
		{"revise": "planning", "retry": "acceptance", "accepted": END,
			"needs-decision": "human_decision", "awaiting-approval": "human_decision"})
	return graph.compile(checkpointer=checkpointer)
