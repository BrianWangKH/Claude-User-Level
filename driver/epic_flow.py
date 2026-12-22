"""Epic planning graph. Only a reviewed, question-free batch leaves the graph as Feature plans."""

import hashlib
import json
import os
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from driver import config, epic_plan, flow_judge_node, nodes, plan_branch, spec_reviewer_node
from driver.agent_report import textOf
from driver.budgets import roleBudgets


class EpicState(TypedDict, total=False):
	flow_judge_outcome: str
	run: str
	cwd: str
	plan: str
	plan_fingerprint: str
	protected_plan: str
	planning_rounds: int
	answers: int
	decisions: list[str]
	tasks: list[dict]
	findings: str
	message: str
	outcome: str
	plans: dict[str, str]


def promptOf(state, completed):
	context = {"merged_topics": completed, "decisions": state.get("decisions", []),
		"remaining_tasks": state.get("tasks", []), "review_findings": state.get("findings", "")}
	return f"Read the Epic request at {state['plan']}. Planning context:\n{json.dumps(context, ensure_ascii=False)}"


def planningRole(name, runner, evidenceDir, budget, completed):
	def prompt(state):
		return promptOf(state, completed)

	def identity(state):
		return {"context_sha256": hashlib.sha256(prompt(state).encode()).hexdigest()}

	return nodes.roleNode(name, runner, evidenceDir, budget, prompt, identityOf=identity, resumeCheckpoints=True)


def stop(reason):
	return {"outcome": "needs-decision", "message": reason, "plans": {}}


def proposal(update, completed):
	report = update.get("report", {})
	if report.get("STATUS") != "DONE":
		return stop(update.get("message") or textOf(report) or "epic-pm did not return a completed plan")
	tasks = report.get("tasks")
	try:
		epic_plan.featurePlans(tasks, completedTopics=completed)
	except (ValueError, plan_branch.PlanBranchError) as error:
		return stop(str(error))
	questions = [f"{task['branch']}: {' '.join(question.splitlines())}"
		for task in tasks for question in task["open_questions"]]
	message = "\n".join(f"Q{i}: {question}" for i, question in enumerate(questions, 1))
	return {"tasks": tasks, "message": message, "outcome": "questions" if questions else "review"}


def plannerNode(pm, completed):
	def run(state):
		count = state.get("planning_rounds", 0)
		if count >= config.homeValue("budget", "flow_review_rounds_max"):
			return stop("Epic planning round limit reached")
		update = pm({**state, "failed_rounds": count})
		return {**proposal(update, completed), "planning_rounds": count + 1, "plans": {}}
	return run


def reviewNode(review, completed):
	def run(state):
		update = review({**state, "failed_rounds": state["planning_rounds"] - 1})
		report = update.get("report", {})
		outcome, reason = spec_reviewer_node.verdictOf(report, "epic-reviewer")
		if outcome == "approved":
			return {"outcome": outcome, "message": "", "plans": epic_plan.featurePlans(state["tasks"], completedTopics=completed)}
		if outcome in ("questions", "findings"):
			return {"outcome": outcome, "message": reason, "findings": textOf(report)}
		return stop(update.get("message") or reason)
	return run


def recordDecision(state, source, answer):
	entry = f"{state['message']}\n{source}: {answer}"
	return {"decisions": [*state.get("decisions", []), entry], "outcome": "revise", "message": ""}


def decisionNode(judge):
	def withContext(state):
		context = json.dumps(state.get("decisions", []), ensure_ascii=False)
		return judge({**state, "message": f"Earlier decisions: {context}\nCurrent questions:\n{state['message']}"})

	questions = flow_judge_node.questionsNode(withContext)

	def run(state):
		update = questions(state)
		if update["flow_judge_outcome"] == flow_judge_node.CLEAR:
			result = recordDecision(state, "Flow Judge", update["judge_answers"])
		else:
			result = stop(state["message"] + "\n" + update["message"] + "\n" + textOf(update.get("report", {})))
		return {**result, "flow_judge_outcome": update["flow_judge_outcome"]}
	return run


def askPerson(state):
	answer = nodes.interruptNode("needs-decision")(state)["decision"]
	if not isinstance(answer, str) or not answer.strip():
		return stop(state["message"])
	return {**recordDecision(state, "User", answer), "answers": state.get("answers", 0) + 1, "planning_rounds": 0}


def protectRequest(state):
	if not state.get("plan_fingerprint") or not state.get("plan"):
		raise ValueError("Epic planning requires a fingerprinted request")
	return {"protected_plan": os.path.join(state["cwd"], state["plan"]), "plans": {}}


def buildPlanningGraph(runner, evidenceDir, checkpointer, *, completedTopics=(), budgets=None):
	"""The integration driver supplies verified merged topics. No role output can extend that set."""
	completed = tuple(completedTopics)
	values = roleBudgets(budgets)
	pm = planningRole("epic-pm", runner, evidenceDir, values["epic-pm"], completed)
	review = planningRole("epic-reviewer", runner, evidenceDir, values["epic-reviewer"], completed)
	judge = flow_judge_node.flowJudgeNode(runner, evidenceDir, values["flow-judge"])
	graph = StateGraph(EpicState)
	graph.add_node("request", protectRequest)
	graph.add_node("epic_pm", plannerNode(pm, completed))
	graph.add_node("epic_review", reviewNode(review, completed))
	graph.add_node("judge_questions", decisionNode(judge))
	graph.add_node("needs_decision", askPerson)
	graph.add_edge(START, "request")
	graph.add_edge("request", "epic_pm")
	graph.add_conditional_edges("needs_decision", lambda state: state["outcome"],
		{"needs-decision": "needs_decision", "revise": "epic_pm"})
	for name, routes in (
		("epic_pm", {"review": "epic_review", "questions": "judge_questions"}),
		("epic_review", {"approved": END, "findings": "epic_pm", "questions": "judge_questions"}),
		("judge_questions", {"revise": "epic_pm"}),
	):
		graph.add_conditional_edges(name, lambda state: state["outcome"], {**routes, "needs-decision": "needs_decision"})
	return graph.compile(checkpointer=checkpointer)
