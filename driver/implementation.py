"""Implementation only. Pass run, cwd, test_plan, scope and optional red_required.

Embed the compiled graph as a node. On needs_decision keep its state, supply
person_decision and re-enter. buildStandalone supplies a human interrupt instead.
Carry failed_rounds across calls: it identifies role evidence and Git trailers.
"""

import os
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from driver import (
	change_source,
	commit_node,
	config,
	git,
	minor_fix,
	nodes,
	role_guard,
	security_gate,
	static_gate,
)
from driver.budgets import roleBudgets
from driver.qa_node import qaNode
from driver.red_cases import redCasesNode


class ImplementationState(TypedDict, total=False):
	run: str
	cwd: str
	topic: str
	main_dir: str
	test_plan: str
	plan: str
	protected_plan: str
	plan_fingerprint: str
	role_budgets: dict
	feature_flow: bool
	upgraded: dict  # completed implementation roles, true once sent back for repair
	sessions: Annotated[dict, minor_fix.mergeSessions]
	failed_rounds: int
	merge_attempt: int
	answers: int
	person_decision: str
	message: str
	round_message: str
	role_snapshot: dict
	role_guard_outcome: str
	role_guard_reminders: list
	qa_outcome: str
	report: dict
	gate: dict
	check_events: list
	static_facts: str
	coverage_report: str
	coverage_missing: list
	coverage_derives_targets: bool
	coverage_command_hint: str
	coverage_measured: bool
	coverage_reason: str
	coverage_seconds: float
	coverage_workers: int
	crap_report: str
	tests_passed: bool
	checked_head: str
	commit: str
	commit_status: str
	outcome: str
	scope: str
	red_required: bool
	implementation_head: str
	implementation_stop: dict
	retries: int
	qa_rounds: int  # profile limits are per role, even with a shared profile
	developer_rounds: int
	next_step: str
	verified_tree: dict


class TopicSource(change_source.WorktreeSource):
	"""Scan current files, including committed topic paths and untracked additions."""

	def __init__(self, baseRef):
		self.baseRef = baseRef

	def changes(self, cwd):
		base = git.baseCommit(cwd, self.baseRef)
		diff = git.git(cwd, "diff", "--name-status", "-z", "-M", base, "--")
		changes = change_source.parseNameStatus(diff)
		return changes + [item for item in git.changedFiles(cwd) if item["status"] == "?"]


class TestSource(change_source.WorktreeSource):
	"""Pending implementation stays in the checkout during a coverage repair."""

	def changes(self, cwd):
		tests = commit_node.testPathsOf(cwd, git.git)
		return [item for item in git.changedFiles(cwd) if role_guard.matchesAny(item["path"], tests)]


def stop(step, reason, evidence=None):
	return {"outcome": "needs_decision", "next_step": END, "implementation_head": "",
		"implementation_stop": {"resume_node": step, "reason": reason, "evidence": evidence or {}}}


def enter(state, first=None):
	if first is None and state["scope"] not in ("both", "qa", "dev"):
		raise ValueError("scope must be both, qa or dev")
	pending = state.get("implementation_stop")
	if pending and not state.get("person_decision"):
		return {"next_step": END}
	first = first or ("developer_snapshot" if state["scope"] == "dev" else "qa_snapshot")
	update = {"next_step": pending["resume_node"] if pending else first, "outcome": "running",
		"implementation_stop": {}, "implementation_head": "", "retries": 0, "qa_rounds": 0, "developer_rounds": 0}
	if pending:
		if pending["resume_node"].endswith("_snapshot"):
			return {**update, "answers": state.get("answers", 0) + 1,
				"failed_rounds": state["failed_rounds"] + 1}
		return {**update, "person_decision": ""}
	return {**update, "failed_rounds": state.get("failed_rounds", -1) + 1,
		"round_message": state.get("message", ""), "red_required": state.get("red_required", state["scope"] == "both")}


def roundLimit(state, role, evidence):
	"""(state counter, limit) of one return to role: its profile's max_rounds, else the shared limit."""
	own = config.runtimeProfiles().get(role, {}).get("max_rounds")
	if own:
		return role + "_rounds", own
	if not state.get("feature_flow"):
		return "retries", config.driverValue("driver_minor_fix_rounds_max_count")
	if "commit_status" in evidence:
		return "retries", config.homeValue("budget", "flow_refused_commits_max")
	return "retries", config.homeValue("quality", "developer_blocks_max")


def retry(state, scope, reason, evidence, step=None):
	role = "developer" if scope == "dev" else "qa"
	counter, limit = roundLimit(state, role, evidence)
	count = state.get(counter, 0) + 1
	step = step or ("developer_snapshot" if scope == "dev" else "qa_snapshot")
	update = {"scope": scope, "message": reason, "failed_rounds": state["failed_rounds"] + 1,
		counter: count, "next_step": step,
		"upgraded": minor_fix.repairModels(state, [role])}
	if count >= limit:
		update.update(stop(step, reason, evidence))
	return update


def snapshotStep(role):
	def take(state):
		update = nodes.roleSnapshotNode()(state)
		before = update["role_snapshot"]
		guard = before.get("guard")
		if not guard or not (guard["tests"] or guard["qaConfig"]):
			return stop(role + "_snapshot", before.get("error", "missing test path classification"))
		return {**update, "next_step": role}
	return take


def guardStep(role):
	def compare(state):
		update = nodes.roleCompareNode(role)(state)
		if update["role_guard_outcome"] not in minor_fix.GUARD_PASSED:
			return {**update, **stop(role + "_guard", update["message"], update)}
		done = (state.get("qa_outcome") == minor_fix.QA_DONE if role == "qa"
			else state.get("report", {}).get("STATUS") == minor_fix.STATUS_DONE)
		if not done:
			reason = state.get("message") if role == "qa" or not state.get("report") else ""
			return stop(role + "_snapshot", reason or role + " did not finish", state.get("report"))
		return {**update, "upgraded": {role: False, **state.get("upgraded", {})},
			"next_step": "qa_gates" if role == "qa" else "dev_gates"}
	return compare


def splitRepair(state, gate, failedScope):
	if gate["name"] == "crap-gate":
		return {**retry(state, "qa", gate["message"], gate), "red_required": False}
	return retry(state, failedScope, gate["message"], gate)


def runChecks(state, checks, source, failedScope, success, repair=splitRepair):
	"""Keep the coverage result for CRAP. Unrecognised outcomes always stop."""
	update = {"check_events": []}
	with change_source.using(source):
		for check in checks:
			started = time.monotonic()
			result = check({**state, **update})
			update.update(result)
			gate = result["gate"]
			event = {"name": gate["name"], "status": gate["status"], "seconds": time.monotonic() - started}
			if gate["name"] == "red-check":
				event["cases"] = len(state.get("red_check_cases", []))
			update["check_events"].append(event)
			if gate["name"] == "coverage-gate" and gate["status"] == "skipped":
				return {**update, **stop(state["next_step"], gate["message"] or "test suite was skipped", gate)}
			if gate["status"] == "block":
				return {**update, **repair(state, gate, failedScope)}
			if not gate["passed"] or gate["status"] not in ("pass", "skipped"):
				return {**update, **stop(state["next_step"], gate["message"], gate)}
	return {**update, "next_step": success}


def commitStep(kind):
	step = "commit_tests" if kind == commit_node.TESTS else "commit_impl"
	commit = nodes.scriptCommitNode(node=step, kind=kind)

	def run(state):
		cwd = state["cwd"]
		before = state["verified_tree"]
		current = role_guard.snapshot(cwd, git.git)
		# After a crash the commit may already exist. Only its exact identity can replay.
		pairs = commit_node.identityPairs(state["run"], step, state["failed_rounds"], state.get("merge_attempt", 0))
		if before != current and not commit_node.ownCommit(cwd, pairs, git.git):
			return stop(step, "checkout changed after validation")
		update = commit(state)
		status = update["commit_status"]
		if status == commit_node.ERROR:
			return {**update, **stop(step, update["message"])}
		if kind == commit_node.TESTS:
			if status != commit_node.COMMITTED:
				return {**update, **retry(state, state["scope"], update["message"], update)}
			return {**update, "next_step": "developer_snapshot" if state["scope"] == "both" else "dev_gates",
				"red_required": False, "message": state["round_message"]}
		paths, _ = commit_node.splitPaths([item["path"] for item in git.changedFiles(cwd)])
		if paths:
			return stop(step, "uncommitted paths remain", {"paths": paths})
		head = git.git(cwd, "rev-parse", "HEAD").strip()
		return {**update, "outcome": "success", "implementation_head": head, "next_step": END,
			"message": "", "person_decision": ""}
	return run


def developerChecks(state, checks, source):
	request = (state.get("report") or {}).get("NEEDS-TEST")
	update = runChecks(state, checks, source, "dev", "commit_impl")
	if not state.get("feature_flow") or not request or request == "none":
		return update
	if update["next_step"] == "commit_impl":
		return {**update, **stop("developer_snapshot", request, {"test_request": request})}
	if update.get("gate", {}).get("status") == "block" and update["next_step"] != END:
		return {**update, "next_step": "qa_snapshot", "scope": "both", "red_required": False,
			"message": request + "\n" + update["message"]}
	return update


def buildImplementation(adapter, evidenceDir, coverageScanner, crapJudge, *, staticScanner=None, securityScanner=None,
		redScanner=None, baseRef=None, budgets=None, checkpointer=None):
	"""Inject the same role runner, evidence directory and scanners as buildMinorFix."""
	language = config.driverValue("driver_minor_fix_coverage_language")
	profile = config.loadJson("home.json")["toolchains"]["languages"].get(language, {})
	facts = os.path.join(evidenceDir, config.driverValue("driver_minor_fix_facts_file_name"))
	security = nodes.securityGateNode(securityScanner or security_gate.scanChanges)
	scan = staticScanner or (lambda cwd: static_gate.scanStatic(cwd, factsFile=facts))
	red = nodes.redCheckNode(redScanner or minor_fix.redScannerOf(language), baseRef)
	coverage = nodes.coverageGateNode(coverageScanner)
	crap = nodes.crapGateNode(crapJudge)

	def start(state):
		return {**enter(state), "role_budgets": roleBudgets(state.get("role_budgets", budgets))}

	def qa(state):
		role = qaNode(adapter, evidenceDir, state["role_budgets"]["qa"])
		return {**minor_fix.consumesDecision(role)(state), "next_step": "qa_guard"}

	def developer(state):
		role = nodes.roleNode("developer", adapter, evidenceDir, state["role_budgets"]["developer"], minor_fix.developerPromptOf)
		return {**minor_fix.consumesDecision(role)(state), "next_step": "developer_guard"}

	def qaGates(state):
		checks = [security, minor_fix.staticBranchNode(scan, facts)]
		extra = {}
		if state["red_required"]:
			extra = redCasesNode(profile.get("extensions", []))(state)
			if not extra.get("red_check_cases"):
				return stop("qa_snapshot", extra["message"], extra)
			checks.insert(0, red)
		return runChecks({**state, **extra}, checks, TestSource(), state["scope"], "commit_tests")

	def devGates(state):
		checks = [security, minor_fix.staticBranchNode(scan, facts), coverage, crap]
		return developerChecks(state, checks, TopicSource(baseRef))

	steps = {"enter": start, "qa_snapshot": snapshotStep("qa"), "qa": qa, "qa_guard": guardStep("qa"),
		"qa_gates": qaGates, "commit_tests": commitStep(commit_node.TESTS), "developer_snapshot": snapshotStep("developer"),
		"developer": developer, "developer_guard": guardStep("developer"), "dev_gates": devGates,
		"commit_impl": commitStep(commit_node.IMPL)}
	return compileSteps(steps, checkpointer)


def compileSteps(steps, checkpointer):
	graph = StateGraph(ImplementationState)
	for name, action in steps.items():
		graph.add_node(name, checkedStep(name, action))
		graph.add_conditional_edges(name, lambda state: state["next_step"])
	graph.add_edge(START, "enter")
	return graph.compile(checkpointer=checkpointer)


def checkedStep(name, action):
	def checked(state):
		try:
			if name.endswith("_gates"):
				before = role_guard.snapshot(state["cwd"], git.git)
				update = action(state)
				return {**update, "verified_tree": before}
			return action(state)
		except (git.GitError, OSError) as error:
			return stop(name, str(error))
	return checked


def buildStandalone(child, checkpointer, handler=None):
	"""Optional parent handler returns an answer or None to escalate to the person."""
	def decide(state):
		answer = handler(state["implementation_stop"]) if handler else None
		return {"person_decision": answer or ""}

	def ask(state):
		return {"person_decision": interrupt(state["implementation_stop"])}

	graph = StateGraph(ImplementationState)
	graph.add_node("implementation", child)
	graph.add_node("decide", decide)
	graph.add_edge(START, "implementation")
	graph.add_conditional_edges("implementation", lambda state: "decide" if state["implementation_stop"] else END)
	graph.add_node("human", ask)
	graph.add_conditional_edges("decide", lambda state: "implementation" if state["person_decision"] else "human")
	graph.add_edge("human", "implementation")
	return graph.compile(checkpointer=checkpointer)
