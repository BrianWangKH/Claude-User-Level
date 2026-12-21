"""Feature parent. Planning and independent acceptance surround the shared implementation graph."""

import os

from driver import config, flow_judge_node, minor_fix, topic_tmp, verify_gate
from driver.spec_planner_node import specPlannerNode
from driver.spec_reviewer_node import specReviewerNode
from driver.verifier_node import verifierNode


class FeatureState(minor_fix.MinorFixState, total=False):
	feature_flow: bool
	test_requests: int
	spec_planner_outcome: str
	spec_review_outcome: str
	judge_answers: str
	spec_findings: str
	planning_rounds: int
	inferred_spec: str
	verifier_outcome: str
	review_rounds: int
	approved_once: bool


PLANNING_RETURNS = {"spec_planner": ("spec_planner", "spec-planner"),
	"judge_questions": ("spec_planner", "spec-planner")}
RETURNS = PLANNING_RETURNS | {"spec_review": ("spec_review", "spec-reviewer"), "verify": ("verify", None), "verifier": ("verifier", "verifier")}


def inferredSpecPathOf(state):
	"""In the code reviewer's own temp directory: it writes the file, the verifier only reads it."""
	return os.path.join(topic_tmp.roleTmpDir(state["topic"], "code-reviewer"), config.driverValue("driver_inferred_spec_name"))


def planningNode(planner, feature=True):
	def run(state):
		count = state.get("planning_rounds", 0)
		if count >= config.homeValue("budget", "flow_review_rounds_max"):
			return {"spec_planner_outcome": "limit", "planning_rounds": 0, "message": "planning round limit reached"}
		path = os.path.join(os.path.dirname(state["plan"]), "tests", state["topic"] + ".md")
		update = planner({**state, "failed_rounds": count, "test_plan": path, "feature_flow": True})
		if update["spec_planner_outcome"] == "done" and not os.path.isfile(os.path.join(state["cwd"], path)):
			update.update(spec_planner_outcome="error", message=f"missing test plan: {path}")
		return {**update, "feature_flow": feature, "test_plan": path, "planning_rounds": count + 1,
			"judge_answers": "", "spec_findings": ""}
	return run


def specNode(review):
	def run(state):
		update = review({**state, "failed_rounds": state["planning_rounds"] - 1})
		if update["spec_review_outcome"] == "findings":
			update["spec_findings"] = update["message"]
		return update
	return run


def questionsNode(judge):
	def run(state):
		update = judge({**state, "decision_kind": "questions", "failed_rounds": state["planning_rounds"]})
		if update.get("flow_judge_outcome") != flow_judge_node.CLEAR:
			return update
		lines = flow_judge_node.decisionsOf(flow_judge_node.textOf(update["report"]))
		expected = sorted(line.partition(":")[0] for line in state["message"].splitlines())
		if sorted(line.split()[1] for line in lines) != expected:
			return {**update, "flow_judge_outcome": "error", "message": "missing or duplicate question answers"}
		return {**update, "judge_answers": "\n".join("- " + line.partition(" ")[2] for line in lines)}
	return run


def boundedReview(review):
	def run(state):
		approved = state.get("approved_once", False)
		key = "flow_post_approve_rounds_max" if approved else "flow_review_rounds_max"
		count = state.get("review_rounds", 0)
		if count >= config.homeValue("budget", key):
			return {"review_outcome": "limit", "review_rounds": 0, "message": "review round limit reached"}
		update = review(state)
		first = not approved and update.get("review_outcome") == "approved"
		return {"inferred_spec": "", "verifier_outcome": "", **update, "approved_once": approved or first,
			"review_rounds": 0 if first else count + 1}
	return run


def afterVerification(state):
	return {"pass": "verifier", "skipped": "verifier", "block": "judge_verify"}.get(
		state.get("verify_outcome"), "needs_decision")


def afterVerifier(state):
	return {"pass": "merge_origin", "fail": "judge_verify"}.get(state.get("verifier_outcome"), "needs_decision")


def requestJudge(judge):
	def run(state):
		count = state.get("test_requests", 0)
		if count >= config.homeValue("budget", "flow_needs_test_max"):
			return {"flow_judge_outcome": "limit", "test_requests": 0, "message": "test request limit reached"}
		return {**judge({**state, "decision_kind": "approve"}), "test_requests": count + 1}
	return run


def afterRequest(state):
	if state.get("flow_judge_outcome") in ("clear", "todo-only"):
		return "count_to_developer"
	return minor_fix.afterJudge(state)


def afterImplementation(state):
	stop = state["implementation_state"].get("implementation_stop") or {}
	if stop.get("evidence", {}).get("test_request"):
		return "judge_test_request"
	if stop.get("evidence", {}).get("status") == "error" or stop.get("evidence", {}).get("STATUS") == "CHECKPOINT":
		return "needs_decision"
	return minor_fix.afterImplementation(state)


def afterMode(state):
	if minor_fix.afterFlowMode(state) == "needs_decision":
		return "needs_decision"
	return "facts" if state["flow_mode"] == minor_fix.LOCAL_MODE else "pr_wait"


def afterRoute(state):
	target = minor_fix.afterJudgeRoute(state)
	if target == "merge_origin":
		return "verify" if state.get("inferred_spec") else "needs_decision"
	return target


def afterReview(state):
	if state.get("review_outcome") == "limit" or state.get("report", {}).get("STATUS") == "CHECKPOINT":
		return "needs_decision"
	return minor_fix.afterReview(state)


def connectReview(graph):
	graph.add_conditional_edges("implementation", afterImplementation,
		["mutation_gate", "merge_start", "judge", "needs_decision", "judge_test_request"])
	graph.add_conditional_edges("code_reviewer", afterReview,
		["review_mutant", "judge_route", "review_followups", "judge", "needs_decision"])
	graph.add_conditional_edges("judge_route", afterRoute,
		["count_to_qa", "count_to_qa_only", "count_to_developer", "verify", "needs_decision"])
	graph.add_conditional_edges("review_mutant", minor_fix.afterReviewMutant,
		{"merge_origin": "verify", "judge_route": "judge_route", "judge": "judge"})


def verifyJudge(judge):
	def material(state):
		return state["gate"]["message"] if state["last_node"] == "verify" else state["message"]

	counter, maxCalls = minor_fix.judgeBound(True, minor_fix.VERIFY_KIND)
	route = minor_fix.judgeNode(judge, maxCalls, kind=minor_fix.ROUTE_KIND, materialOf=material, deferrable=False, counter=counter)

	def run(state):
		update = route(state)
		if not update.get("message"):
			update["message"] = material(state)
		return update
	return run


def addPlanning(graph, add, adapter, evidence, values, judge, feature):
	planner = specPlannerNode(adapter, evidence, values["spec-planner"])
	add("spec_planner", minor_fix.consumesDecision(planningNode(planner, feature)))
	add("judge_questions", questionsNode(judge))
	ready = "spec_review" if feature else "implementation"
	graph.add_conditional_edges("plan_setup", minor_fix.afterPlan,
		{"implementation": "spec_planner", "judge": "needs_decision"})
	graph.add_conditional_edges("spec_planner", lambda s: {"done": ready, "questions": "judge_questions"}.get(
		s["spec_planner_outcome"], "needs_decision"), [ready, "judge_questions", "needs_decision"])
	graph.add_conditional_edges("judge_questions", lambda s: "spec_planner" if s["flow_judge_outcome"] == "clear"
		else "needs_decision", ["spec_planner", "needs_decision"])


def addFeatureNodes(graph, add, adapter, evidence, values, judge, leaving, scan):
	consume = minor_fix.consumesDecision
	add("spec_review", consume(specNode(specReviewerNode(adapter, evidence, values["spec-reviewer"]))))
	add("verify", verify_gate.verifyGateNode(scan))
	add("verifier", consume(verifierNode(adapter, evidence, values["verifier"])))
	graph.add_node("judge_test_request", leaving(requestJudge(judge)))
	graph.add_conditional_edges("judge_test_request", afterRequest,
		["count_to_qa", "count_to_qa_only", "count_to_developer", "needs_decision"])
	graph.add_node("judge_verify", leaving(verifyJudge(judge)))
	graph.add_conditional_edges("spec_review", lambda s: {"approved": "implementation", "questions": "judge_questions",
		"findings": "spec_planner"}.get(s["spec_review_outcome"], "needs_decision"),
		["implementation", "judge_questions", "spec_planner", "needs_decision"])
	graph.add_conditional_edges("verify", afterVerification, ["verifier", "judge_verify", "needs_decision"])
	graph.add_conditional_edges("verifier", afterVerifier, ["merge_origin", "judge_verify", "needs_decision"])
	graph.add_conditional_edges("judge_verify", minor_fix.afterJudge,
		["count_to_qa", "count_to_qa_only", "count_to_developer", "needs_decision"])
	graph.add_conditional_edges("mode_check", afterMode, ["facts", "pr_wait", "needs_decision"])


def buildFeatureFlow(*args, inferredSpecPath=None, verifyScanner=None, **kwargs):
	return minor_fix.buildTopicGraph(*args, feature=True, inferredSpecPath=inferredSpecPath or inferredSpecPathOf,
		verifyScanner=verifyScanner or minor_fix.scanVerifyOfState, **kwargs)
