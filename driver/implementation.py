"""Implementation only. Pass run, cwd, test_plan, scope and optional red_required.

Embed the compiled graph as a node. On needs_decision keep its state, supply
person_decision and re-enter. buildStandalone supplies a human interrupt instead.
A stop at the gates takes only the answers of decisions.py: retry, or a repair by one role. Any other answer keeps the stop.
The QA stage's static gate blocks QA for the test files only. A finding in another file is deferred: the tests are committed,
and the developer runs next with the finding in the prompt. The developer's gates judge the whole topic, so nothing is committed
as implementation while the finding is there.
Carry failed_rounds across calls: it identifies role evidence and Git trailers.
"""

import contextlib
import os
import time
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from driver import (
	change_source,
	commit_node,
	config,
	coverage_gate,
	decisions,
	environment_config,
	environment_node,
	git,
	given_programs,
	green_proof,
	minor_fix,
	nodes,
	red_check,
	red_language,
	role_guard,
	security_gate,
	static_gate,
	tested_content,
)
from driver.budgets import roleBudgets
from driver.qa_node import qaNode
from driver.red_cases_node import redCasesNode

RUNS_TESTS = ("red-check", "coverage-gate")  # a failure of these can come from a file the commit leaves out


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
	deferred_findings: list  # what the last qa gates left to the developer (static_gate.forTests), until the tests' commit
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
	red_round: bool  # the round's own red_required: commit_tests clears that key, a later repair by qa needs it again
	tests_pending: bool  # a developer repair before the tests were committed: they pass their gates and commit first
	tests_committed: bool  # a qa repair after the tests were committed: with no new test change there is nothing to commit
	gate_warnings: dict  # gate -> what its newest run did not check (nodes.gateWarnings)
	implementation_head: str
	implementation_stop: dict
	retries: int
	qa_rounds: int  # profile limits are per role, even with a shared profile
	developer_rounds: int
	next_step: str
	verified_tree: dict
	green_cases: list  # MinorFixState's
	environment_approval: dict  # the person's approvals of environment tests (environment_node.py), the parent's
	tested_tree: str  # the git tree the last gates ran on (tested_content.py): the implementation commit must hold it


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
		return leaveStop(state, pending, update)
	red = state.get("red_required", state["scope"] == "both")
	return {**update, "failed_rounds": state.get("failed_rounds", -1) + 1, "round_message": state.get("message", ""),
		"red_required": red, "red_round": red, "tests_pending": False, "tests_committed": False, "deferred_findings": []}


def leaveStop(state, pending, update):
	"""How the child goes on from the stop pending that the person answered."""
	if environment_node.approvedStop(pending, state.get(environment_node.APPROVAL)):
		return {**update, "next_step": "qa_gates", "person_decision": ""}  # the round itself is done: its gates run again, no role
	if pending["resume_node"].endswith("_snapshot"):
		return {**update, "answers": state.get("answers", 0) + 1,
			"failed_rounds": state["failed_rounds"] + 1}
	step = decisions.gateStepOf(pending, state["scope"])
	if step:
		return answerGates(state, pending, step, update)
	return {**update, "person_decision": ""}


def answerGates(state, pending, step, update):
	"""The person's answer to a stop at the gates (decisions.py). retry enters the gates again. A repair is a counted round of
	one role, and its way back to the commit leads through the gates of everything still uncommitted:
	- repair qa: the tests pass the qa gates again, then the developer gates run. After the tests' commit the red check is
	  the round's own again (red_round); a state without that key asks for it.
	- repair dev: the developer gates run. Tests that are not committed yet pass their own gates and commit first.
	An answer that is none of them keeps the stop."""
	answer = state["person_decision"]
	hot = state["scope"] == "hot"
	choices = decisions.choicesFor(hot)
	refused = decisions.refusalOf(answer, choices)
	if refused:
		return {"next_step": END, "person_decision": "", "implementation_stop": {**pending, "refused": refused}}
	choice = decisions.parse(answer, choices)
	if choice.action == decisions.RETRY:
		return {**update, "next_step": step, "person_decision": ""}
	role = {decisions.QA: "qa", decisions.DEV: "developer", decisions.WORKER: "worker"}[choice.role]
	counter, _ = roundLimit(state, "qa" if hot else role, pending.get("evidence") or {})
	update = {**update, counter: 1, "next_step": role + "_snapshot", "message": pending["reason"],
		"failed_rounds": state["failed_rounds"] + 1, "answers": state.get("answers", 0) + 1,
		"upgraded": minor_fix.repairModels(state, [role])}
	if step == "qa_gates":
		return {**update, "tests_pending": choice.role == decisions.DEV}
	if step == "dev_gates" and choice.role == decisions.QA:
		return {**update, "scope": "qa", "red_required": state.get("red_round", True), "tests_committed": True}
	return {**update, "scope": state["scope"] if hot else "dev"}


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
		return {**update, "upgraded": {role: False, **state.get("upgraded", {})}, "next_step": gatesAfter(role, state)}
	return compare


def gatesAfter(role, state):
	"""The gates a finished role goes to: its own, except that uncommitted tests a developer repair waits on go first, and
	that a qa repair which changed no committed test has only the developer gates left to run."""
	if role == "developer":
		return "qa_gates" if state.get("tests_pending") else "dev_gates"
	if state.get("tests_committed") and not TestSource().changes(state["cwd"]):
		return "dev_gates"
	return "qa_gates"


def splitRepair(state, gate, failedScope):
	if gate["name"] == "crap-gate":
		return {**retry(state, "qa", gate["message"], gate), "red_required": False}
	return retry(state, failedScope, gate["message"], gate)


def runChecks(state, checks, source, failedScope, success, repair=splitRepair):
	"""Keep the coverage result for CRAP. Unrecognised outcomes always stop. Every check runs on one export of the content
	the commit will hold (tested_content.py)."""
	with change_source.using(source), tested_content.exported(state["cwd"]) as content:
		update = runChecksOn(content, state, checks, failedScope, success, repair)
	return {**content.localized(update), "tested_tree": content.tree}


def checkEvent(gate, state, seconds):
	"""The record of one gate run in check_events."""
	event = {"name": gate["name"], "status": gate["status"], "seconds": seconds}
	if gate["name"] == "red-check":
		event["cases"] = len(state.get("red_check_cases", []))
	if gate.get("deferred"):
		event["deferred"] = gate["deferred"]
	if gate.get("older_build_sources"):
		event["older_build_sources"] = gate["older_build_sources"]
	return event


def goesOn(gate, success):
	"""Whether the round goes on after this gate. Deferred findings (static_gate.forTests) are no pass: only the commit of the
	tests goes on with them, since the developer runs next."""
	if gate["status"] == static_gate.DEFERRED:
		return success == "commit_tests"
	return gate["passed"] and gate["status"] in ("pass", "skipped")


def runChecksOn(content, state, checks, failedScope, success, repair):
	update = {"check_events": [], "deferred_findings": []}
	view = {**state, "cwd": content.path}
	for check in checks:
		started = time.monotonic()
		result = check({**view, **update})
		gate = result["gate"]
		if gate["name"] in RUNS_TESTS:
			gate = {**gate, "message": content.explained(gate["status"], gate["message"])}
		update.update(result, gate=gate)
		update["gate_warnings"] = nodes.gateWarnings({**view, **update}, gate)
		update["check_events"].append(checkEvent(gate, state, time.monotonic() - started))
		update["deferred_findings"] += gate.get("deferred", [])
		if gate["name"] == "coverage-gate" and gate["status"] == "skipped":
			return {**update, **stop(state["next_step"], gate["message"] or "test suite was skipped", gate)}
		if gate["status"] == "block":
			return {**update, **repair(state, gate, failedScope)}
		if not goesOn(gate, success):
			return {**update, **stop(state["next_step"], gate["message"], gate)}
	return {**update, "next_step": success}


def commitProblem(cwd, state, step, gates):
	"""The stop of an implementation commit that does not hold exactly what the gates tested, or None."""
	paths, _ = commit_node.splitPaths([item["path"] for item in git.changedFiles(cwd)])
	if paths:
		return stop(step, "uncommitted paths remain", {"paths": paths})
	if tested_content.treeOfHead(cwd) != state.get("tested_tree"):
		return stop(gates, config.driverValue("driver_tested_content_changed_reason"))
	return None


def afterTests(state):
	"""Where the tests' commit goes: the developer when the round has one to run or the qa gates deferred findings to it, with
	their text after the round's own message; else the developer's gates."""
	deferred = state.get("deferred_findings")
	update = {"next_step": "developer_snapshot" if state["scope"] == "both" or deferred else "dev_gates", "red_required": False,
		"tests_pending": False, "tests_committed": False, "deferred_findings": [], "message": state["round_message"]}
	if not deferred:
		return update
	return {**update, "scope": "dev" if state["scope"] == "qa" else state["scope"],
		"message": "\n".join(text for text in (state["round_message"], *deferred) if text),
		"upgraded": minor_fix.repairModels(state, ["developer"])}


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
			return stop(step, decisions.CHANGED_AFTER_GATES)
		update = commit(state)
		status = update["commit_status"]
		if status == commit_node.ERROR:
			return {**update, **stop(step, update["message"])}
		if kind == commit_node.TESTS:
			if status != commit_node.COMMITTED:
				return {**update, **retry(state, state["scope"], update["message"], update)}
			if state.get("tests_pending"):  # the developer ran in this round already: its next run is a new attempt (evidenceIdentity)
				update = {**update, "answers": state.get("answers", 0) + 1}
			return {**update, **afterTests(state)}
		wrong = commitProblem(cwd, state, step, "worker_gates" if kind is None else "dev_gates")
		if wrong:
			return wrong
		head = git.git(cwd, "rev-parse", "HEAD").strip()
		return {**update, "outcome": "success", "implementation_head": head, "next_step": END,
			"message": "", "person_decision": ""}
	return run


def withGreenCases(state, base, changed, update):
	"""The update of a qa round's gates, after a pass with the topic's list of green cases: the earlier ones this round left alone and
	that still exist, then those of the changed cases that pass on the base. No key while there is none."""
	if update["next_step"] != "commit_tests":
		return update
	earlier = state.get("green_cases") or []
	kept = [case for case in earlier if case not in changed]
	with contextlib.suppress(SyntaxError, ValueError, red_check.RedError, red_language.Skipped):  # the proof itself reports it
		kept = green_proof.standing(state["cwd"], base, kept)
	cases = [*kept, *red_check.casesOf(changed, update.get("red_check_passing") or [])]
	return {**update, "green_cases": cases} if cases or earlier else update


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


def redSteps(cwd, base, extra, red):
	"""The red-check steps of a qa round. extra: what redCasesNode gave; the cases of an environment leave it, for no gate can
	see them red. A language without a red check (red_check_skipped) gives the step that shows the warning."""
	skipped = extra.pop("red_check_skipped", None)
	extra["red_check_cases"] = environment_node.splitCases(cwd, base, extra["red_check_cases"])
	if skipped is not None:
		return [lambda _: nodes.redUpdate("skipped", skipped)]
	return [red] if extra["red_check_cases"] else []


def buildImplementation(adapter, evidenceDir, coverageScanner, crapJudge, *, staticScanner=None, securityScanner=None,
		redScanner=None, baseRef=None, budgets=None, checkpointer=None):
	"""Inject the same role runner, evidence directory and scanners as buildMinorFix."""
	facts = os.path.join(evidenceDir, config.driverValue("driver_minor_fix_facts_file_name"))
	security = nodes.securityGateNode(securityScanner or security_gate.scanChanges)
	scan = staticScanner or (lambda cwd: static_gate.scanStatic(cwd, factsFile=facts))
	red = nodes.redCheckNode(redScanner or minor_fix.scanRedOfTopic, baseRef)
	coverage = nodes.coverageGateNode(given_programs.giving(coverageScanner, coverage_gate.errorResult, baseRef))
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
		checks = [security, minor_fix.staticBranchNode(static_gate.forTests(scan), facts)]
		extra, changed = {}, []
		base = git.baseCommit(state["cwd"], baseRef)
		try:
			if state["red_required"]:
				extra = redCasesNode(baseRef)(state)
				if "red_check_skipped" not in extra and not extra.get("red_check_cases"):
					return stop("qa_snapshot", extra["message"], extra)
				changed = extra["red_check_cases"]
				checks[:0] = redSteps(state["cwd"], base, extra, red)
			update = runChecks({**state, **extra}, checks, TestSource(), state["scope"], "commit_tests")
			update = withGreenCases(state, base, changed, update)
			asked = environment_node.qaStop(state, base, update["tested_tree"]) if update["next_step"] == "commit_tests" else None
		except environment_config.EnvironmentFault as error:
			return stop("qa_gates", environment_node.errorText(error))
		return update if asked is None else {**update, **stop("qa_snapshot", *asked)}

	def devGates(state):
		checks = [security, minor_fix.staticBranchNode(scan, facts), coverage, crap]
		return developerChecks(state, checks, TopicSource(baseRef))

	steps = {"enter": start, "qa_snapshot": snapshotStep("qa"), "qa": qa, "qa_guard": guardStep("qa"), "qa_gates": qaGates,
		"commit_tests": commitStep(commit_node.TESTS), "developer_snapshot": snapshotStep("developer"), "developer": developer,
		"developer_guard": guardStep("developer"), "dev_gates": devGates, "commit_impl": commitStep(commit_node.IMPL)}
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


def stopChoices(stop, scope):
	"""The answers this child's stop takes (decisions.choicesFor), () for free text."""
	return decisions.choicesFor(scope == "hot") if decisions.gateStepOf(stop, scope) else ()


def buildStandalone(child, checkpointer, handler=None):
	"""Optional parent handler returns an answer or None to escalate to the person."""
	def choicesOf(state):
		return stopChoices(state["implementation_stop"], state["scope"])

	def decide(state):
		answer = handler(state["implementation_stop"]) if handler else None
		refused = decisions.refusalOf(answer, choicesOf(state)) if answer else ""
		if refused:  # the person decides instead, and sees why
			return {"person_decision": "", "implementation_stop": {**state["implementation_stop"], "refused": refused}}
		return {"person_decision": answer or ""}

	def ask(state):
		choices = choicesOf(state)
		request = {**state["implementation_stop"], "choices": list(choices)}
		return {"person_decision": nodes.validAnswer(request, choices, lambda refused: {**request, "refused": refused})}

	graph = StateGraph(ImplementationState)
	graph.add_node("implementation", child)
	graph.add_node("decide", decide)
	graph.add_edge(START, "implementation")
	graph.add_conditional_edges("implementation", lambda state: "decide" if state["implementation_stop"] else END)
	graph.add_node("human", ask)
	graph.add_conditional_edges("decide", lambda state: "implementation" if state["person_decision"] else "human")
	graph.add_edge("human", "implementation")
	return graph.compile(checkpointer=checkpointer)
