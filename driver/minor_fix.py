"""Minor fix owns the worktree, decisions, mutation, review and merge.

The implementation child runs QA and development through classified commits.
Re-enter it for review fixes and resume its saved stop after a decision.
An outstanding Git conflict stays in the parent: only merge_complete can commit
the combined index. A moved HEAD requires fresh gates before mutation and review.
"""

import datetime
import json
import os
from functools import partial
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from driver import (change_source, config, coverage_gate, create_worktree_node, decisions, environment_node, finish_worktree_node, git,
	given_programs, green_proof, local_merge_node, merge_checks, merge_origin_node, merge_queue, mutation_gate, project_test_command, red_check,
	red_language, role_guard, run_cost, run_status, security_gate, static_gate, tested_content, todo_node, topic_language, verification_modes,
	verify_gate, worktree_life)
from driver.adapter import STATUS_DONE
from driver.agent_report import textOf
from driver.budgets import roleBudgets
from driver.code_reviewer_node import APPROVED, FINDINGS, codeReviewerNode, withFixRequest
from driver.flow_judge_node import ASK_USER, CLEAR, MUST_FIX, TODO, TODO_ONLY, flowJudgeNode, followUpNode
from driver.nodes import (coverageGateNode, crapGateNode, gateWarnings, interruptNode, mutationGateNode, personDecisionOf,
	planGuard, reviewMutantGateNode, roleCompareNode, roleNode, roleSnapshotNode, securityGateNode, staticGateNode)
from driver.qa_node import DONE as QA_DONE, qaNode

BLOCKED_KIND = "blocked"  # the escalation of a blocked or failed role (agents/flow-judge.md)
ROUTE_KIND = "route"  # the review's findings and the survivors: the judge routes them to qa, the developer or both
VERIFY_KIND = "verify"  # the counter of verify failures; the judge is asked a route decision
PLAN_OK = worktree_life.PLAN_OK
LOCAL_MODE = config.driverValue("driver_local_merge_flow_mode")
PR_MODE = config.driverValue("driver_pr_flow_mode")
CONFLICT_ROLE_NODES = {config.driverValue("driver_merge_conflict_source_role"): "developer_snapshot",
	config.driverValue("driver_merge_conflict_test_role"): "qa_snapshot"}  # a conflicted role -> its snapshot node
WORKTREE_CREATED = create_worktree_node.CREATED
JUDGE_LIMIT = "limit"  # the judge-call bound of the run is reached: the person decides
DEFERRED = "deferred"  # the judge's todo-only verdict on a blocked stop: its items are deferred to the blocked role (deferralOf)
QA_ROUTE_MARKER = "must-fix qa "  # a judge DECISION line that routes to qa
NO_FIX_QA = ("", "none")
GUARD_PASSED = (role_guard.CLEAN, role_guard.NOTICE)
COVERAGE_GATE = "coverage-gate"
STATUS_BLOCK = "block"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"
FANOUT_PASS = "pass"
FANOUT_BLOCK = "block"
FANOUT_ERROR = "error"
FANOUT_SEVERITY = {FANOUT_PASS: 0, FANOUT_BLOCK: 1, FANOUT_ERROR: 2}
GATE_FANOUT = {"pass": FANOUT_PASS, "skipped": FANOUT_PASS, "block": FANOUT_BLOCK}  # any other status is an error
QA_FANOUT = {**GATE_FANOUT, static_gate.DEFERRED: FANOUT_PASS}  # the developer's gates come next and judge every file
QA_BRANCHES = ("security-qa", "static-qa")
DEVELOPER_BRANCHES = ("security-dev", "static-dev", "coverage-dev")
MERGE_DEV_BRANCHES = ("security-merge", "static-merge", "coverage-merge")  # the merge gates, as the developer's round runs them
REVIEW_APPROVAL = config.driverValue("driver_person_review_approval")  # the resume value of the person's approval of a held merge


def mergeSessions(current, update):
	"""The reducer of sessions and of branch_results: the entries of update replace those of the same key, the others stay."""
	return {**(current or {}), **(update or {})}


def mergeItemsByKey(current, update):
	"""The reducer of followup_items: an entry of update replaces the entry of the same key (its position stays), the others stay."""
	merged = {item["key"]: item for item in current or []}
	for item in update or []:
		merged[item["key"]] = item
	return list(merged.values())


def todayText():
	"""The default clock of the todo dates: today's date as YYYY-MM-DD (buildMinorFix takes an injected one)."""
	return datetime.date.today().isoformat()


class MinorFixState(TypedDict, total=False):
	implementation_state: dict
	implementation_head: str
	run: str
	role_budgets: dict  # resolved once at start and retained in the LangGraph checkpoint
	cwd: str
	plan: str  # the feature (minor fix) plan path, relative to the worktree: the flow judge reads it
	test_plan: str  # the test plan path the qa node reads (the minor fix's plan file), relative to the worktree
	failed_rounds: int
	message: str
	report: dict
	gate: dict
	commit: str
	commit_status: str
	outcome: str
	decision: str
	decision_kind: str  # the flow judge's decision kind, always BLOCKED_KIND here
	judge_calls: int  # flow-judge calls made in this run (judgeBound); a feature run counts only blocked stops here
	route_judge_calls: int  # a feature run's review routing calls (judgeBound)
	verify_judge_calls: int  # a feature run's verify failure calls (judgeBound)
	flow_judge_outcome: str  # ask-user, must-fix, clear, error, or JUDGE_LIMIT
	qa_outcome: str
	role_snapshot: dict
	role_guard_outcome: str
	role_guard_reminders: list
	developer_ran: bool  # set once the developer role has run: the red check is for the qa rounds before it
	branch_results: Annotated[dict, mergeSessions]  # branch name -> the update of that parallel gate branch
	fanout_outcome: str  # the worst branch of the last fan-out: pass, block or error
	gate_warnings: dict  # gate -> what its newest run did not check (nodes.gateWarnings), shown by status
	static_facts: str
	coverage_report: str
	coverage_missing: list
	coverage_derives_targets: bool
	coverage_command_hint: str
	coverage_seconds: float
	coverage_workers: int
	tests_passed: bool
	checked_head: str  # the commit the passed tests ran on (set by the coverage gate and the commit node); None when cleared
	review_head: str  # the commit the code reviewer approved (set by code_reviewer_node); None when cleared
	merge_rerun_due: bool  # a merge moved HEAD: the committed-head gate and the review are owed (cleared by a review-mutant pass)
	merge_rerun_count: int  # the merges of this run that moved HEAD (bounded by driver_minor_fix_merge_moves_max_count)
	review_outcome: str
	findings: list
	coverage_measured: bool
	coverage_reason: str
	mutation_survivors: list  # the mutation gate's survivors of the round (recorded; the flow judge routes them after the review)
	mutation_results: list  # every judged mutant of the mutation gate's round (caught and survived), for the code reviewer
	crap_report: str  # a coverage repair request, cleared on pass
	route_roles: list  # the roles the round that is entered must run: ["qa"] skips the developer after qa; [] or both runs all
	review_mutants: list  # the code reviewer's mutants (code_reviewer_node); [] when none
	green_cases: list  # the topic's test cases a red check found passing on the base: the reviewer's mutants must turn them red (green_proof.py)
	review_green_mutants: list  # the code reviewer's mutants for green_cases, beside review_mutants
	review_mutation: dict  # the review-mutant gate's result: status, message, survivors (its own key, never the gate's), green (each green case)
	main_dir: str  # the main checkout: create_worktree runs there, the merge and finish keys read it
	branch: str  # the topic's branch (type/scope/topic)
	target: str  # the target branch argument of create_worktree (absent or empty: the configured one)
	topic: str
	target_record: str  # the target record's text at creation (tracked): the worktree's own copy is held to it
	create_status: str  # created, refused or error (create_worktree_node); only created lets the worktree life go on
	plan_status: str  # ok or error (worktree_life.makePlanNode)
	protected_plan: str  # absolute worktree path copied from the owner-authored main topic plan
	plan_fingerprint: str  # SHA-256 of the copied plan bytes, held in the trusted checkpoint
	verify_planned: bool  # the topic's real-data spec exists (worktree_life.plannedFlags)
	verifier_planned: bool  # the real-data spec has a verifier section
	verify_outcome: str  # the verify gate's status (pass, block, error, skipped): merge_checks reads it
	merge_status: str  # merge_origin: merged, up_to_date, conflict, error; local merge, PR wait and merge_complete as theirs
	merge_commit: str
	merge_conflicts: list  # the conflicted files of a merge that stopped ({"path", "status"})
	merge_route: dict  # the conflict route: {status, roles, decision}
	merge_stage: bool  # True while a merge is in progress (the conflict left MERGE_HEAD): the gates then end at merge_complete
	merge_pending: list  # the conflicted roles still to run in this merge stage, in order
	merge_next: str  # the conflicted role the stage runs next ("" when none is left)
	merge_attempt: int  # the conflict rounds of the run (their evidence is kept apart)
	flow_mode: str  # local, pr or "" (flow_mode node)
	facts_error: str
	already_merged: dict
	# the merge facts (local_merge_node.FACT_KEYS): an undeclared key is dropped by LangGraph and the merge is then refused
	head: str
	main_branch: str
	target_contained: bool
	worktree_dirty: bool
	changed_paths: list
	changed_since_review: list
	held_paths: list
	held_blobs: dict  # the blob each held path has at HEAD (the content the person reviews)
	added_urls: list
	quality_config: dict
	environment_required: dict
	environment_records: dict
	environment_base: str
	finish_status: str  # removed, not_ready, skipped or error (finish_worktree_node)
	branch_cleanup_hint: str
	cost_status: str  # recorded or error: the run's cost record (finish_worktree_node.costUpdate); the finish result is never changed by it
	cost_message: str  # the recorded totals, or the reason the record failed
	upgraded: dict  # completed implementation roles, true once sent back for repair
	sessions: Annotated[dict, mergeSessions]  # role -> the CLI session id its last run printed
	review_count: int  # the code reviews of the run that gave a clear verdict (their number keys followup_items)
	followup_items: Annotated[list, mergeItemsByKey]  # the reviewer's FOLLOW-UP and NEEDS-DECISION items of the run (key, review, id, kind, body, decision, text, date); decision "" is pending
	equivalent_mutants: Annotated[list, mergeItemsByKey]  # the survivors the flow judge judged indistinguishable (key, file, line, kind, reason): the gates skip them in later rounds
	followup_judge_calls: int  # follow-up flow-judge calls made in this run (bounded by driver_minor_fix_followup_judge_calls_max_count)
	followup_outcome: str  # clear, must-fix or ask-user (followUpNode)
	todo_status: str  # written or error (todo_node)
	last_node: str  # the step that ran last (tracked on every node but the judge and the stop): the stuck step of a stop
	person_decision: str  # the person's answer to the stop, for the role that works the stopped step (cleared once it ran)
	deferred_items: list  # the todo items a blocked stop's judge deferred to its role in this run (a second deferral of one stops)
	answers: int  # the person's answers to stops of this run (each answer makes its later role runs new attempts)
	environment_approval: dict  # kind -> the person's approval of its tests (environment_node.py); only the decision node writes it
	environment_status: str  # what environment_gate found: none, pass, approve, test, failed, refused or error
	environment_view: dict  # what its stop shows the person
	environment_answered: str  # ANSWERED_KEY
	environment_result: dict  # kind -> the modes, reasons and outcome of the judged run, for the execution report
	person_review_lifted: dict  # the held content the person approved (merge_checks.personReviewOf); a change holds again


def promptOf(state):
	return personDecisionOf(f"Run {state['run']}, round {state.get('failed_rounds', 0)}.\n{state.get('message', '')}".rstrip(), state)


def planLines(state):
	"""Where the developer reads the feature plan and, when it is a second file, the test plan."""
	plan, testPlan = state.get("plan"), state.get("test_plan")
	if not plan:
		return ""
	lines = config.driverValue("driver_developer_plan_text").format(plan=plan)
	if testPlan and testPlan != plan:
		lines += " " + config.driverValue("driver_developer_test_plan_text").format(test_plan=testPlan)
	return lines + "\n"


def developerPromptOf(state, role="developer"):
	"""The developer's prompt: promptOf, the plan files (planLines), the project test command line of role
	(project_test_command) and the last-turn instruction to write the PR description (file name from config)."""
	instruction = config.driverValue("driver_developer_pr_description_text")
	testLine = project_test_command.testCommandLine(state["cwd"], role)
	return f"{promptOf(state)}\n{planLines(state)}{testLine}\n{instruction.format(file=config.driverValue('driver_pr_description_file'))}"


def developerNode(role):
	def node(state):
		update = role(state)
		status = update.get("report", {}).get("STATUS")
		if status != STATUS_DONE and "message" not in update:
			update = {**update, "message": f"developer STATUS: {status or 'missing'}"}
		return {**update, "developer_ran": True}

	return node


def reviewNode(review):
	"""Wraps codeReviewerNode: an approval that still names test gaps (FIX-QA) is not an approval, and a finding's message
	names both routes so qa and the developer both see what was asked of them."""
	def node(state):
		update = review(state)
		report = update.get("report", {})
		qaRoute = report.get("FIX-QA", "none") not in NO_FIX_QA
		if update.get("review_outcome") == APPROVED and qaRoute:
			return {**update, "review_outcome": "error", "review_head": None, "review_mutants": [],
				"review_green_mutants": [],
				"message": "code-reviewer VERDICT APPROVE with test gaps (FIX-QA)"}
		if update.get("review_outcome") == APPROVED:
			return {**update, "outcome": "approved"}
		if update.get("review_outcome") == FINDINGS:
			message = (f"code-reviewer VERDICT CHANGES REQUESTED; FIX-QA {report.get('FIX-QA', 'none')}; "
				f"FIX-DEVELOPER {' '.join(update.get('findings', []))}")
			return {**update, "message": message}
		return update

	return node


def reviewMutantRouteNode(gate):
	"""reviewMutantGateNode with its developer message: a block or an error carries its text in message (the gate's own key
	review_mutation keeps the status and the survivors). A pass (or skipped) clears merge_rerun_due: the review that passed this
	gate ran after the committed-head gate, on the head the merge check reads."""
	def node(state):
		update = gate(state)
		result = update["review_mutation"]
		message = result["message"] if result["status"] in (STATUS_BLOCK, STATUS_ERROR) else ""
		cleared = {"merge_rerun_due": False} if GATE_FANOUT.get(result["status"]) == FANOUT_PASS else {}
		return {**update, "message": message, **cleared}

	return node


def staticBranchNode(scanner, factsFile):
	"""staticGateNode as a parallel branch. Its gate has no status of its own, so the scanner's status is read back and put in
	the gate: an error is then an error at the join, never a block."""
	statuses = []

	def recording(cwd):
		result = scanner(cwd)
		statuses.append(result.status)
		return result

	node = staticGateNode(recording, factsFile=factsFile)

	def branch(state):
		update = node(state)
		return {**update, "gate": {**update["gate"], "status": statuses.pop()}}

	return branch


def branchOf(name, node):
	"""One parallel branch: its update goes under its name in branch_results and no other key."""
	def branch(state):
		return {"branch_results": {name: node(state)}}

	return branch


def fanOutJoin(names, outcomes=GATE_FANOUT):
	"""The join of a fan-out: it waits for every named branch (an edge from all of them), merges the branches' keys except gate
	and message into the state, takes the coverage gate as the state's gate, and routes by the worst branch (fanout_outcome).
	outcomes: what each gate status counts as; any other status is an error.
	The message joins the text of every block and error, so a counted round or the flow judge sees all findings at once."""
	def node(state):
		results = state.get("branch_results") or {}
		update, texts, outcome, gate = {}, [], FANOUT_PASS, None
		warnings = state.get("gate_warnings") or {}
		for name in names:
			branch = results.get(name)
			if branch is None:
				texts.append(config.driverValue("driver_minor_fix_fanout_missing_text").format(name=name))
				outcome = FANOUT_ERROR
				continue
			branchGate = branch.get("gate") or {}
			warnings = gateWarnings({"gate_warnings": warnings}, branchGate)
			branchOutcome = outcomes.get(branchGate.get("status"), FANOUT_ERROR)
			if branchOutcome != FANOUT_PASS:
				texts.append(branchGate.get("message") or name)
			if FANOUT_SEVERITY[branchOutcome] > FANOUT_SEVERITY[outcome]:
				outcome = branchOutcome
			update.update({key: value for key, value in branch.items() if key not in ("gate", "message")})
			if branchGate.get("name") == COVERAGE_GATE:
				gate = branchGate
		if gate is not None:
			update["gate"] = gate
		return {**update, "message": "\n".join(text for text in texts if text), "fanout_outcome": outcome,
			"gate_warnings": warnings}

	return node


def startNode(state):
	"""The pass-through before a fan-out: an edge to each branch from here, so every branch starts together."""
	return {}


def repairModels(state, roles):
	"""Only a role that already delivered work can be sent back for repair."""
	return {role: active or role in roles for role, active in state.get("upgraded", {}).items()}


def countTo(roles):
	"""One failed round: counts it, keeps the message the next role of that round reads, and sets the roles the round runs
	(route_roles): the round after qa runs the developer unless the roles are qa alone."""
	def node(state):
		message = state.get("message") or state.get("crap_report") or ""
		return {"failed_rounds": state.get("failed_rounds", 0) + 1, "message": message, "route_roles": list(roles),
			"upgraded": repairModels(state, roles)}

	return node


def afterQa(state):
	return "qa_guard" if state.get("qa_outcome") == QA_DONE else "judge"


def afterCreate(state):
	"""The worktree is made (created) before anything else; before plan setup no role can run, so preserve the creation error for the person."""
	return "plan_setup" if state.get("create_status") == WORKTREE_CREATED else "needs_decision"


def afterPlan(state):
	return "implementation" if state.get("plan_status") == PLAN_OK else "judge"


def afterMergedHead(state):
	"""A merge that moved HEAD owes the merge gates and the review: merge_start, unless the merges of the run are over the
	bound (the judge's)."""
	return "judge" if state.get("merge_rerun_count", 0) > config.driverValue("driver_minor_fix_merge_moves_max_count") else "merge_start"


def afterMergeOrigin(state):
	"""A merge that moved HEAD goes to the committed-head gate; up to date goes to the flow mode (nothing moved, nothing owed);
	a conflict goes to the conflict route; any error is the judge's."""
	status = state.get("merge_status")
	if status == merge_origin_node.MERGED:
		return afterMergedHead(state)
	if status == merge_origin_node.UP_TO_DATE:
		return "mode_check"
	return "conflict_route" if status == merge_origin_node.CONFLICT else "judge"


def committedNode(source, node):
	"""node run under the given change source: every gate it calls reads its file list and range from source (the committed range
	in the merge stage, the test files at a conflict round's QA gates), never the worktree's whole uncommitted change."""
	def run(state):
		with change_source.using(source):
			return node(state)

	return run


def afterConflictRoute(state):
	"""routed goes to the conflicted roles; a decision or an error is the judge's (the merge stays in progress)."""
	return "conflict_next" if (state.get("merge_route") or {}).get("status") == merge_origin_node.ROUTED else "judge"


def afterConflictNext(state):
	"""The next conflicted role (developer, then qa), or the gates when none is left."""
	return CONFLICT_ROLE_NODES.get(state.get("merge_next"), "qa_start")


def afterFlowMode(state):
	"""local mode merges locally; the PR mode waits for the person; no known mode (unreadable) is the person's: a flow mode is
	not a judgement, so no judge is asked."""
	mode = state.get("flow_mode")
	if mode in (LOCAL_MODE, PR_MODE):
		return "verify_merge"  # the script check of the real-data spec, before the merge or the PR wait
	return "needs_decision"


def afterVerifyMerge(state):
	"""A passed (or skipped: no real-data spec) script check goes on to the flow mode's merge or PR wait; a block or an error
	is a judgement (the judge routes it)."""
	status = (state.get("gate") or {}).get("status")
	return environment_node.NODE if status in ("pass", "skipped") else "judge"


def afterEnvironment(state):
	"""Nothing needed, or a run that stands for this HEAD, goes on to the flow mode's merge or PR wait. A failed run goes to
	the flow judge, which may only name the role that repairs it. Anything else is the person's: an approval, a run, an error."""
	status = state.get("environment_status")
	if status in environment_node.GOES_ON:
		return "facts" if state.get("flow_mode") == LOCAL_MODE else "pr_wait"
	return "judge_route" if status == environment_node.FAILED else "needs_decision"


def verifyMergeNode(scan):
	"""The minor-fix script verify: the verify gate over the topic's real-data spec. No agent verifier and no inferred spec
	here (the feature flow has those); the scan is the gate's scan (state -> result), by default the verify script."""
	return verify_gate.verifyGateNode(scan)


def scanVerifyOfState(state):
	return verify_gate.scanVerify(state["cwd"], state["topic"], state["run"], state["main_dir"])


def afterLocalMerge(state):
	"""merged finishes the worktree; a hold for review (check 5 alone) is the person's, with no judge; any other refusal or
	error is the judge's."""
	status = state.get("merge_status")
	if status == local_merge_node.MERGED:
		return "finish_worktree"
	return "needs_decision" if status == local_merge_node.HELD else "judge"


def afterMergeComplete(state):
	"""A completed merge (the merge in progress is now a commit) moved HEAD: it goes to the committed-head gate like a clean merge."""
	return afterMergedHead(state) if state.get("merge_status") == merge_origin_node.MERGED else "judge"


def afterPrWait(state):
	return "finish_worktree" if state.get("merge_status") == merge_origin_node.MERGED else "judge"


def afterFinish(state):
	"""A removed worktree goes to the todo node (the recorded items, then the plan's delete); any other finish result is the
	judge's, and the worktree is kept (nothing is recorded or deleted)."""
	return "todo_write" if state.get("finish_status") == finish_worktree_node.REMOVED else "judge"


def afterGuard(next_):
	"""A passed guard goes to next_, or in a merge stage to the next conflicted role."""
	def route(state):
		if state.get("role_guard_outcome") not in GUARD_PASSED:
			return "judge"
		return "conflict_next" if state.get("merge_stage") else next_

	return route


def afterDeveloper(state):
	return "developer_guard" if state.get("report", {}).get("STATUS") == STATUS_DONE else "judge"


def afterFanOut(next_, failed):
	"""The route of a join: pass goes to next_, a block to failed (its counted
	round), an error to the judge."""
	def route(state):
		outcome = state.get("fanout_outcome")
		return {FANOUT_PASS: next_, FANOUT_BLOCK: failed}.get(outcome, "judge")

	return route


def pendingOf(state):
	"""The reviewer's follow-up and needs-decision items no judge has answered yet (followup_items, decision "")."""
	return [item for item in state.get("followup_items") or [] if not item.get("decision")]


def afterReview(state):
	"""An approval with pending follow-up items is judged first (review_followups); an approval goes to the review mutants; a
	findings review (CHANGES REQUESTED) is routed by the flow judge (judge_route: qa, the developer, or both); an error is the
	judge's. The reviewer's mutants run only after an approval."""
	outcome = state.get("review_outcome")
	if outcome == APPROVED and pendingOf(state):
		return "review_followups"
	if outcome == APPROVED:
		return "review_mutant"
	if outcome == FINDINGS:
		return "judge_route"
	return "judge"


def afterFollowUps(state):
	"""followUpNode's answer: clear goes on to the review mutants; a must-fix goes to qa when one of its lines names qa, else to the
	developer; ask-user (and anything else the node could not settle) is the person's."""
	outcome = state.get("followup_outcome")
	if outcome == CLEAR:
		return "review_mutant"
	if outcome == MUST_FIX:
		return "count_to_qa" if QA_ROUTE_MARKER in state.get("message", "") else "count_to_developer"
	return "needs_decision"


def afterTodoWrite(state):
	"""The todo record and the plan delete: written ends the run; an error is the person's (nothing was deleted)."""
	return END if state.get("todo_status") == todo_node.WRITTEN else "needs_decision"


def afterReviewMutant(state):
	"""The review-mutant gate: a survivor of the reviewer's mutants or of the gate's round is the flow judge's (judge_route); a pass
	with no survivor goes on to the merge of the target; an error goes to the judge."""
	status = (state.get("review_mutation") or {}).get("status")
	if status == STATUS_BLOCK or (status in ("pass", "skipped") and state.get("mutation_survivors")):
		return "judge_route"
	if status in ("pass", "skipped"):
		return "merge_origin"
	return "judge"


def afterJudge(state):
	"""A deferral goes back to the blocked step (stopReturnOf). A must-fix route goes to qa when any of its lines names qa, else to
	the developer; every other answer is the person's. Before the worktree exists there is no role to route to: every answer is
	the person's."""
	if state.get("flow_judge_outcome") == DEFERRED:
		return stopReturnOf(state)[0]
	if state.get("flow_judge_outcome") != MUST_FIX or state.get("create_status") != WORKTREE_CREATED:
		return "needs_decision"
	roles = routeRolesOf(state.get("message", ""))
	if state.get("last_node") == "implementation" and not canReroute(state, roles):
		return "needs_decision"
	if "qa" in roles:
		return "count_to_qa" if "developer" in roles else "count_to_qa_only"
	return "count_to_developer"


QA_ONLY = ["qa"]  # route_roles of a round that sends the change to qa alone: the developer does not run after qa's commit


def routeRolesOf(message):
	"""The roles the flow judge's must-fix lines name, qa first: ["qa"], ["developer"] or both; [] for none."""
	return [role for role in ("qa", "developer") if f"DECISION: must-fix {role} " in message]


def afterJudgeRoute(state):
	"""The route verdict (judge_route): a must-fix goes to qa alone (count_to_qa_only), to qa and the developer (count_to_qa, qa
	first), or to the developer alone. None or todo only: the survivors are accepted (merge_origin, the review was approved);
	a findings review is not routed, and the judge never passes a review, so it is the person's. Any other answer is the person's,
	and after a failed environment run every answer but a must-fix: the judge can't accept such a failure."""
	outcome = state.get("flow_judge_outcome")
	if outcome == MUST_FIX:
		roles = state.get("route_roles") or []
		if "qa" in roles:
			return "count_to_qa" if "developer" in roles else "count_to_qa_only"
		return "count_to_developer"
	if outcome in (CLEAR, TODO_ONLY) and not failedEnvironment(state):
		return "merge_origin"  # the flow judge decides: none or todo goes on (a findings review's overruled note is kept)
	return "needs_decision"


def judgedMaterialOf(state):
	"""What the route verdict is about: a failed environment run alone, else every recorded finding (routeMaterialOf)."""
	return stopReasonOf(state) if failedEnvironment(state) else routeMaterialOf(state)


def failedEnvironment(state):
	return state.get(LAST_NODE_KEY) == environment_node.NODE


def canReroute(state, roles):
	"""A new round cannot discard a guard violation, a script failure or pending QA work (tests_pending: tests a developer
	repair left uncommitted)."""
	child = state["implementation_state"]
	step = child["implementation_stop"]["resume_node"]
	if child.get("tests_pending"):
		return False
	return step in ("developer_snapshot", "worker_snapshot") or (step == "qa_snapshot" and "qa" in roles)


def implementationInput(state, previous):
	roles = state.get("route_roles") or []
	scope = "dev" if roles == ["developer"] else "qa" if roles == QA_ONLY and state.get("developer_ran") else "both"
	data = {key: state[key] for key in ("run", "cwd", "topic", "main_dir", "plan", "test_plan", "protected_plan",
		"plan_fingerprint", "feature_flow", "role_budgets", "sessions", "upgraded", "message", "person_decision", "answers",
		"gate_warnings", "green_cases", environment_node.APPROVAL) if key in state}
	data.update(scope=scope, failed_rounds=previous.get("failed_rounds", -1),
		red_required=not state.get("developer_ran") or state.get("review_outcome") == FINDINGS)
	return data


def streamChild(child, data):
	progress = run_status.CHILD_PROGRESS.get()
	for kind, value in child.stream(data, stream_mode=["debug", "values"]):
		if kind == "values":
			result = value
		elif progress:
			progress(value)
	return result


def implementationNode(child):
	"""Keep the child's private continuation separate from parent review and retry counters."""
	def run(state):
		previous = state.get("implementation_state") or {}
		resume = previous.get("implementation_stop") and state.get("last_node") == "implementation"
		if resume:
			data = {**previous, "upgraded": state.get("upgraded", {}), "person_decision": state.get("person_decision") or "retry",
				environment_node.APPROVAL: state.get(environment_node.APPROVAL) or {}}
		else:
			data = implementationInput(state, previous)
		# Stream locally so the parent executes the child on the signal-handling thread.
		result = streamChild(child, data)
		return implementationUpdate(state, data, result, bool(resume))
	return run


def implementationUpdate(state, data, result, resume):
	stop = result.get("implementation_stop")
	keys = ("gate", "static_facts", "coverage_report", "coverage_missing", "coverage_derives_targets", "coverage_seconds",
		"coverage_workers", "coverage_measured", "coverage_reason", "coverage_command_hint", "tests_passed", "checked_head",
		"crap_report", "commit", "commit_status", "sessions", "upgraded", "report", "implementation_head", "gate_warnings",
		"green_cases")
	update = {key: result[key] for key in keys if key in result}
	localRounds = result.get("qa_rounds", 0) + result.get("developer_rounds", 0)
	retries = result["failed_rounds"] - data["failed_rounds"] - int(not resume) - localRounds
	continuation = result if stop else {"outcome": result["outcome"], "failed_rounds": result["failed_rounds"]}
	return {**update, "implementation_state": continuation, "person_decision": "", "review_head": None,
		merge_checks.PERSON_REVIEW_KEY: None, "failed_rounds": state.get("failed_rounds", 0) + retries,
		"developer_ran": state.get("developer_ran", False) or not stop or result["scope"] == "dev"
			or bool(stop["evidence"].get("test_request")),
		"message": stop["reason"] if stop else ""}


def afterImplementation(state):
	"""A gate error (or a coverage skip) is the person's in every flow: the judge can neither repair a gate nor route such a
	stop (canReroute). So is a request to approve environment tests: no AI decides it. Any other stop is the judge's."""
	if decisionChoices(state) or environment_node.waitingOf(state):
		return "needs_decision"
	if state["implementation_state"]["outcome"] != "success":
		return "judge"
	return "merge_start" if owedMerge(state) else "mutation_gate"


def afterMutation(state):
	return "code_reviewer" if state["gate"]["status"] in ("pass", "block", "skipped") else "judge"


def afterCrap(state):
	status = state["gate"]["status"]
	if status == "block":
		return "count_to_qa_only"
	if status not in ("pass", "skipped"):
		return "judge"
	return "merge_complete" if inConflict(state) else "mutation_gate"


def stopReasonOf(state):
	"""Why the run stopped: its message, else its gate's message, else the no-reason text."""
	return state.get("message") or (state.get("gate") or {}).get("message") or config.driverValue("driver_minor_fix_no_reason_text")


def blockedMaterialOf(state):
	"""The material of a blocked stop: its reason, with the report of the role that stopped an implementation round."""
	reason = stopReasonOf(state)
	if state.get("last_node") == "implementation":
		stop = (state.get("implementation_state") or {}).get("implementation_stop") or {}
		evidence = stop.get("evidence") or {}
		if evidence.get("STATUS"):
			return reason + "\n" + json.dumps(evidence, ensure_ascii=False, sort_keys=True)
	return reason


def routeMaterialOf(state):
	"""The material of a route verdict: the review's findings text (message), the gate's survivors, the reviewer-added mutants'
	survivors (review_mutation) and the recorded CRAP report. The flow judge sees every recorded result it routes."""
	parts = [state.get("message") or "", textOf(state.get("report", {}))]
	if state.get("mutation_survivors"):
		parts.append(mutation_gate.blockMessage(state["mutation_survivors"]))
	survivors = (state.get("review_mutation") or {}).get("survivors") or []
	if survivors:
		parts.append(mutation_gate.blockMessage(survivors))
	if state.get("crap_report"):
		parts.append(state["crap_report"])
	return "\n".join(part for part in parts if part) or config.driverValue("driver_minor_fix_no_reason_text")


LAST_NODE_KEY = "last_node"
PERSON_DECISION_KEY = "person_decision"
ANSWERED_KEY = "environment_answered"  # approved or tested: the last answer was one of the environment tests, not text
UNTRACKED_NODES = ("judge", "judge_route", "needs_decision")  # they keep last_node: it names the step a stop is stuck at
ROLE_QA, ROLE_DEVELOPER, ROLE_CODE_REVIEWER, ROLE_FLOW_JUDGE = "qa", "developer", "code-reviewer", "flow-judge"
MERGE_MOVE_STEPS = ("merge_origin", "merge_complete")  # a stop there after a merge that moved HEAD owes the merge gates
# the stuck step (last_node of a stop) -> (the node the answer returns to, the role that works that step or None: a script step)
STOP_RETURN = {
	"create_worktree": ("create_worktree", None),
	"plan_setup": ("plan_setup", None),
	"qa": ("qa_snapshot", ROLE_QA),
	"qa_guard": ("qa_snapshot", ROLE_QA),
	"implementation": ("implementation", None),
	"qa_join": ("qa_start", None),
	"developer": ("developer_snapshot", ROLE_DEVELOPER),
	"developer_guard": ("developer_snapshot", ROLE_DEVELOPER),
	"dev_join": ("dev_start", None),
	"crap_gate": ("crap_gate", None),
	"mutation_gate": ("mutation_gate", None),
	"code_reviewer": ("code_reviewer", ROLE_CODE_REVIEWER),
	"review_mutant": ("review_mutant", None),
	"review_followups": ("review_followups", ROLE_FLOW_JUDGE),
	"merge_dev_join": ("merge_start", None),
	"merge_crap": ("merge_crap", None),
	"merge_origin": ("merge_origin", None),
	"conflict_route": ("conflict_route", None),
	"merge_complete": ("merge_complete", None),
	"mode_check": ("mode_check", None),
	"verify_merge": ("verify_merge", None),
	environment_node.NODE: ("merge_origin", None),  # a run may have ended long ago: queue again, merge the target, then read the record
	"local_merge": ("merge_origin", None),  # a hold approved: queue again, merge the target, the gates when it moved, then merge
	"pr_wait": ("pr_wait", None),
	"finish_worktree": ("finish_worktree", None),
	"todo_write": ("todo_write", None),
	"count_to_qa": ("implementation", ROLE_QA),
	"count_to_qa_only": ("implementation", ROLE_QA),
	"count_to_developer": ("implementation", ROLE_DEVELOPER),
}


# every node the judge's verdict can route to: a must-fix's count, a deferral's or an answer's return step, and the person's stop
JUDGE_ROUTE_TARGETS = sorted({target for target, _ in STOP_RETURN.values()}
	| {"merge_start", "count_to_qa", "count_to_qa_only", "count_to_developer", "needs_decision"})


def stopReturnOf(state):
	"""(node, role) the answer to the run's stop returns to: the step it stopped at (last_node). A stop at a merge step after a
	merge that moved HEAD is the bound on the owed merge gates: the gates run (merge_start), the merge is not repeated. A stop with
	no row is a defect of the graph and raises."""
	stuck = state.get(LAST_NODE_KEY)
	if stuck == "implementation":
		step = state["implementation_state"]["implementation_stop"]["resume_node"]
		return "implementation", {"qa_snapshot": ROLE_QA, "developer_snapshot": ROLE_DEVELOPER,
			"worker_snapshot": "hot-fix-worker"}.get(step)
	if stuck and stuck.startswith("count_to_") and inConflict(state):
		return ("developer_snapshot", ROLE_DEVELOPER) if stuck == "count_to_developer" else ("qa_snapshot", ROLE_QA)
	if stuck in MERGE_MOVE_STEPS and state.get("merge_status") == merge_origin_node.MERGED:
		return "merge_start", None
	if stuck not in STOP_RETURN:
		from driver.feature_flow import RETURNS
		if stuck in RETURNS:
			return RETURNS[stuck]
		raise RuntimeError(f"no return step for a stop at {stuck!r} (STOP_RETURN)")
	return STOP_RETURN[stuck]


# the parent steps that stop only on a gate error or a coverage skip (their blocks go to a counted round)
GATE_ERROR_STEPS = ("qa_join", "dev_join", "merge_dev_join", "crap_gate", "merge_crap", "mutation_gate")


def decisionChoices(state, hot=False):
	"""The answers the run's stop takes (decisions.choicesFor), () for free text: a stop caused by a gate error, wherever the
	gate ran. A block that reached the person (the reviewer's mutants, the real-data checks) is a judgement and takes free text."""
	stuck = state.get(LAST_NODE_KEY)
	if stuck == "implementation":
		child = state.get("implementation_state") or {}
		error = bool(decisions.gateStepOf(child.get("implementation_stop") or {}, child.get("scope")))
	elif stuck == "review_mutant":
		error = (state.get("review_mutation") or {}).get("status") == STATUS_ERROR
	elif stuck in ("verify", "verify_merge"):
		error = state.get("verify_outcome") == STATUS_ERROR
	elif stuck == environment_node.NODE:
		error = not environment_node.takesWords(state)
	else:
		error = stuck in GATE_ERROR_STEPS
	return decisions.choicesFor(hot) if error else ()


def describeStop(hot):
	"""describe(state) of the decision node's wait (nodes.interruptNode): the choices of the stop and what each answer does.
	A held merge says itself how it is approved."""
	def describe(state):
		choices = decisionChoices(state, hot)
		if choices:
			return choices, decisions.answerLines(choices)
		if state.get(LAST_NODE_KEY) == "local_merge" and state.get("merge_status") == local_merge_node.HELD:
			return (), []
		if environment_node.takesWords(state):
			return (), decisions.freeLines("implementation", "hot-fix-worker" if hot else ROLE_QA)
		step, role = stopReturnOf(state)
		if step == "implementation" and state.get(LAST_NODE_KEY) == "implementation":
			step = state["implementation_state"]["implementation_stop"]["resume_node"]
		return (), decisions.freeLines(step, role)

	return describe


def structuredAnswers(hot):
	"""acceptsOf of the decision node's wait (nodes.interruptNode): the answers that are no text. The environment tests' own are
	for their stops only; the approval of a held merge is for any stop without choices, as before."""
	def of(state):
		return lambda answer: environment_node.accepts(state)(answer) or (
			answer == REVIEW_APPROVAL and not decisionChoices(state, hot))

	return of


def repairRouteOf(state, hot):
	"""The round a repair answer to a parent step's gate error starts, or "" (no repair, or the implementation child routes
	its own stop). In a merge conflict the count nodes lead to the conflict round's role, else to a new implementation round;
	both lead through every gate again."""
	if state.get(LAST_NODE_KEY) == "implementation" or state.get(ANSWERED_KEY):
		return ""
	if environment_node.takesWords(state):
		return "count_to_developer" if hot else "count_to_qa_only"
	answer = decisions.parse(state.get("decision"), decisionChoices(state, hot))
	if answer is None or answer.action != decisions.REPAIR:
		return ""
	return "count_to_qa_only" if answer.role == decisions.QA else "count_to_developer"


def boundsReset(state):
	"""The counters over their bounds, reset by the answer: each of them sends the next step to the person at once, so the run
	could not go on. After the reset each one counts up to its bound again, and then the run stops and asks again."""
	reset = {}
	if state.get("failed_rounds", 0) >= config.driverValue("driver_minor_fix_rounds_max_count"):
		reset["failed_rounds"] = 0
	for kind in JUDGE_COUNTERS:
		counter, maxCalls = judgeBound(state.get("feature_flow"), kind)
		if state.get(counter, 0) >= maxCalls:
			reset[counter] = 0
	if state.get("followup_judge_calls", 0) >= config.driverValue("driver_minor_fix_followup_judge_calls_max_count"):
		reset["followup_judge_calls"] = 0
	if state.get("merge_rerun_count", 0) > config.driverValue("driver_minor_fix_merge_moves_max_count"):
		reset["merge_rerun_count"] = 0
	return reset


def decisionNodeOf(answer, hot=False):
	"""needs_decision: waits for the person (answer, the interrupt node), then sets what the answer does: the words for the stopped
	step's role (a script step gets none), the counters over their bounds reset, and, for a follow-up stop, the items the flow judge
	asked the person reopened (the flow judge decides them again, with the words). At a gate error (decisionChoices) the
	implementation child reads the answer itself; a repair elsewhere takes the stop's reason along to its role."""
	def node(state):
		_, role = stopReturnOf(state)  # raises before the wait when the stop has no return step
		update = {**answer(state), ANSWERED_KEY: ""}
		if environment_node.accepts(state)(update["decision"]):
			return {**update, **environmentAnswer(state, update["decision"])}
		if decisionChoices(state, hot) or environment_node.takesWords(state):
			repair = repairRouteOf({**state, **update}, hot)
			words = update["decision"] if repair or state[LAST_NODE_KEY] == "implementation" else ""
			return {**update, **boundsReset(state), PERSON_DECISION_KEY: words, "answers": state.get("answers", 0) + 1,
				**({"message": stopReasonOf(state)} if repair else {})}
		return {**update, **boundsReset(state), PERSON_DECISION_KEY: update["decision"] if role else "",
			"answers": state.get("answers", 0) + 1, **liftedHold(state, update["decision"]), **reopenedItems(state)}

	return node


def liftedHold(state, decision):
	"""The held content the person approved, as reviewed; {} at any other stop or for any other answer."""
	isHeld = state.get(LAST_NODE_KEY) == "local_merge" and state.get("merge_status") == local_merge_node.HELD
	return {merge_checks.PERSON_REVIEW_KEY: merge_checks.personReviewOf(state)} if isHeld and decision == REVIEW_APPROVAL else {}


def reopenedItems(state):
	"""At a follow-up stop the items the flow judge asked the person, open again."""
	if state.get(LAST_NODE_KEY) != "review_followups":
		return {}
	reopened = [{**item, "decision": ""} for item in state.get("followup_items") or [] if item.get("decision") == ASK_USER]
	return {"followup_items": reopened} if reopened else {}


def environmentAnswer(state, answer):
	"""What an answer of wt env approve or wt env test does (environment_node: the wait took it, so it is for this stop): the
	approval replaces the earlier ones, and the step it stopped at reads it. The end of a test run only sends the run on: the
	gate reads the record itself."""
	approvals = environment_node.approvalOf(state, answer)
	if approvals is None:
		return {"decision": "environment tests ran", ANSWERED_KEY: "tested", PERSON_DECISION_KEY: ""}
	return {"decision": environment_node.approvalText(approvals), environment_node.APPROVAL: approvals, ANSWERED_KEY: "approved",
		PERSON_DECISION_KEY: ""}


def afterDecision(hot=False):
	def route(state):
		if state.get(ANSWERED_KEY) == "approved" and state.get(LAST_NODE_KEY) == environment_node.NODE:
			return environment_node.NODE
		return repairRouteOf(state, hot) or stopReturnOf(state)[0]

	return route


def held(node):
	"""node, before which the topic's worktree is held to the values from before any role ran (git.trustWorktree). Every node
	of the parent graph is held, so a resume in a new process is too, whichever node it starts at."""
	def run(state):
		if state.get("cwd") and state.get("main_dir"):
			git.trustWorktree(state["main_dir"], state["cwd"], state.get("target_record"))
		return node(state)

	return run


def tracked(name, node):
	"""node, recording its name as last_node. A branch's update (branch_results) is left as it is: parallel branches write no
	shared key. The node that creates the worktree puts the target record's text in the state, where a resume finds it."""
	def run(state):
		update = held(node)(state)
		if update.get("create_status") == WORKTREE_CREATED:
			update = {**update, "target_record": git.readTargetRecord(update["cwd"])}
		if "branch_results" in update:
			return update
		if "gate" in update and "gate_warnings" not in update:
			update = {**update, "gate_warnings": gateWarnings(state, update["gate"])}
		return {**update, LAST_NODE_KEY: name}

	return run


def consumesDecision(node):
	"""node, after which the person's answer is used up: the role that works the stopped step gets it once, in its prompt."""
	def run(state):
		return {**node(state), PERSON_DECISION_KEY: ""}

	return run


def afterMergeDev(state):
	"""The merge commit's developer-side gates: a coverage skip there tested nothing, so the judge decides and no review runs on
	the merge. Any other join outcome routes as afterFanOut."""
	if state.get("fanout_outcome") == FANOUT_PASS and (state.get("gate") or {}).get("status") == STATUS_SKIPPED:
		return "judge"
	return afterFanOut("merge_crap", "count_to_developer")(state)


def afterCount(target):
	"""A round over the bound goes to the judge, whose call bound then ends it with the person. A round the person just asked
	for (a repair answer still waits for its role) is counted and runs: the bound ends loops nobody decided on."""
	def route(state):
		if (state.get("failed_rounds", 0) >= config.driverValue("driver_minor_fix_rounds_max_count")
				and not state.get(PERSON_DECISION_KEY)):
			return "judge"
		return target if inConflict(state) else "implementation"

	return route


# decision kind -> (state key, budget key) of a feature run's flow judge calls
JUDGE_COUNTERS = {BLOCKED_KIND: ("judge_calls", "flow_blocked_decisions_max"),
	ROUTE_KIND: ("route_judge_calls", "flow_route_decisions_max"),
	VERIFY_KIND: ("verify_judge_calls", "flow_verify_decisions_max")}


def judgeNode(judge, maxCalls, kind=BLOCKED_KIND, materialOf=blockedMaterialOf, deferrable=True, counter="judge_calls"):
	"""The flow judge with its call bound: over the bound the judge is not called and the stop goes to the person. The
	judge gets its decision kind and materialOf(state) as material. A blocked stop's todo-only verdict may defer (deferralOf);
	a route verdict never does (its step is not a blocked role's). A blocked stop that goes on to the person keeps its own
	reason, with the judge's text after it."""
	def node(state):
		calls = state.get(counter, 0)
		if calls >= maxCalls:
			return {"flow_judge_outcome": JUDGE_LIMIT, **({"message": stopReasonOf(state)} if kind == BLOCKED_KIND else {})}
		update = judge({**state, "decision_kind": kind, "message": materialOf(state)})
		if deferrable:
			update = deferralOf(state, update)
		update = {**update, counter: calls + 1}
		if kind == BLOCKED_KIND and afterJudge({**state, **update}) == "needs_decision":
			update["message"] = "\n".join(text for text in (stopReasonOf(state), update.get("message")) if text)
		return update

	return node


def overruledNotesOf(state, update, clock):
	"""The note of a findings review the flow judge overruled (none or todo): one item per review, its findings text (the
	review's message) and the judge's why: lines. Kind and key carry the review's number, so every round's note stays."""
	reasons = [line[len("why:"):].strip() for line in ((update.get("report") or {}).get("BODY") or "").splitlines()
		if line.startswith("why:")]
	return [todo_node.overruledItemOf(state.get("message") or "", reasons, state.get("review_count", 0), clock())]


def judgedGreen(state, update):
	"""The review-mutant result with the judge's answer to each green case that is not proven, for the execution report: the
	reason of its equivalent line, else the why: lines, else the answer itself. A case that is no survivor any more keeps what it
	has. {} at any other stop."""
	result = state.get("review_mutation") or {}
	if state.get(LAST_NODE_KEY) != "review_mutant" or not result.get("green"):
		return {}
	equivalents = {item["key"]: item["reason"] for item in update.get("equivalent_mutants") or []}
	general = {"judged": update.get("flow_judge_outcome"), "reason": "; ".join(whyLinesOf(update)) or update.get("message") or ""}
	return {"review_mutation": {**result, "green": mutation_gate.answeredGreen(result["green"], result["survivors"], equivalents, general)}}


def whyLinesOf(update):
	return [line[len("why:"):].strip() for line in textOf(update.get("report") or {}).splitlines() if line.startswith("why:")]


def judgeRouteNode(judge, maxCalls, clock, counter="judge_calls"):
	"""The flow judge's route verdict on the review's findings and the survivors (kind route): its must-fix lines name the roles
	that run (route_roles, qa first); the verdict goes to afterJudgeRoute."""
	node = judgeNode(judge, maxCalls, kind=ROUTE_KIND, materialOf=judgedMaterialOf, deferrable=False, counter=counter)

	def run(state):
		update = node(state)
		if failedEnvironment(state):
			return environmentRoute(state, update)
		followups = list(update.get("followup_items") or [])
		overruled = state.get("review_outcome") == FINDINGS and update.get("flow_judge_outcome") in (CLEAR, TODO_ONLY)
		if overruled:
			followups += overruledNotesOf(state, update, clock)
		return {**update, **judgedGreen(state, update), "route_roles": routeRolesOf(update.get("message") or ""),
			**({"followup_items": followups} if followups else {}),
			**({"review_outcome": config.driverValue("driver_review_overruled_outcome")} if overruled else {})}

	return run


def environmentRoute(state, update):
	"""The judge's answer to a failed environment run: the roles its must-fix lines name, with the failure in their message. A
	verification mode in the answer is an error, which goes to the person: only the person chooses one."""
	texts = [stopReasonOf(state), update.get("message") or ""]
	if verification_modes.namedIn(update.get("report")):
		update = {**update, "flow_judge_outcome": STATUS_ERROR}
		texts[1] = environment_node.modeNamedText("flow judge")
	return {**update, "route_roles": routeRolesOf(texts[1]), "message": "\n".join(dict.fromkeys(text for text in texts if text))}


def deferralOf(state, update):
	"""The update that defers a todo-only verdict of a blocked stop to the blocked role: the items are deferred (deferred_items), the
	role runs again with the deferral in its prompt (person_decision), and the gates run after its run. Only once per item: a verdict
	again on a deferred item is the person's, so the update stays as it is. No role to return to (a script step, or no worktree yet)
	and no todo items keep the update as it is too."""
	if update.get("flow_judge_outcome") != TODO_ONLY or state.get("create_status") != WORKTREE_CREATED:
		return update
	_, role = stopReturnOf(state)
	texts = [item["text"] for item in update.get("followup_items") or [] if item.get("decision") == TODO]
	seen = list(state.get("deferred_items") or [])
	if role is None or not texts or any(text in seen for text in texts):
		return update
	return {**update, "flow_judge_outcome": DEFERRED, "deferred_items": seen + texts,
		"answers": state.get("answers", 0) + 1,  # a deferral answers the stop: the run after it is a new attempt (evidenceIdentity)
		PERSON_DECISION_KEY: config.driverValue("driver_deferred_text").format(items="; ".join(texts))}


def scanRedOfTopic(cwd, base, files, cases):
	"""The red check in the language the repository chooses at base (topic_language.py)."""
	try:
		language = topic_language.languageAt(cwd, base)
	except (topic_language.LanguageError, git.GitError) as error:
		return red_check.RedResult(STATUS_ERROR, f"{config.driverValue('driver_red_check_error_prefix')}{error}")
	return red_language.scanRed(cwd, base, files, cases, language)


def greenScannerOfTopic(baseRef):
	"""The proof of the green cases in the language the repository chooses at base (topic_language.py)."""
	def scan(cwd, cases, mutants):
		try:
			base = git.baseCommit(cwd, baseRef)
			language = topic_language.languageAt(cwd, base)
		except (topic_language.LanguageError, git.GitError) as error:
			return green_proof.ProofResult(STATUS_ERROR, f"{config.driverValue('driver_green_error_prefix')}{error}")
		return green_proof.prove(cwd, base, cases, mutants, language)

	return scan


def flowModeReader(cwd):
	"""The flow mode of the checkout at cwd, or None when it cannot be read (the mode then routes to the judge)."""
	try:
		return git.flowModeOf(cwd)
	except git.GitError:
		return None


def always(state):
	return True


def inConflict(state):
	"""A merge conflict is in progress: its round's gates are the post-merge gates."""
	return bool(state.get("merge_stage"))


def owedMerge(state):
	"""A merge moved HEAD and owes the merge gates and the review (merge_rerun_due)."""
	return bool(state.get("merge_rerun_due"))


def queuedTopic(state):
	return state.get("topic") or state.get("branch") or state["run"]


def queuedNode(node, queueOf, flowModeOf, inStage=always):
	"""node, run by the head of the main checkout's merge queue only: in local mode a run in the merge stage (inStage(state))
	queues and waits its turn before node. A run in any other state, and every PR-mode run, runs node at once."""
	def run(state):
		if inStage(state) and flowModeOf(state["cwd"]) == LOCAL_MODE:
			queueOf(state).waitForTurn(state["run"], queuedTopic(state))
		return node(state)

	return run


def leavingQueue(node, queueOf):
	"""node, after the run has left the merge queue: a stop, a return to a developer or qa round, or the finish after the merge."""
	def run(state):
		queueOf(state).leave(state["run"])
		return node(state)

	return run


def judgeBound(feature, kind):
	"""(state key, limit) of the flow judge calls of one decision kind. A feature run bounds each kind apart, so review
	routing never uses up the blocked stops' calls; a fix run has one shared bound."""
	if not feature:
		return "judge_calls", config.driverValue("driver_minor_fix_judge_calls_max_count")
	counter, key = JUDGE_COUNTERS[kind]
	return counter, config.homeValue("budget", key)


def buildMinorFix(*args, **kwargs):
	return buildTopicGraph(*args, **kwargs)


def buildPlannedFix(*args, **kwargs):
	"""Plan the test cases once, then use the ordinary fix implementation and review routes."""
	return buildTopicGraph(*args, planned=True, **kwargs)


def buildTopicGraph(adapter, evidenceDir, checkpointer, coverageScanner, crapJudge, baseRef=None, staticScanner=None,
		budgets=None, securityScanner=None, redScanner=None, mutationScanner=None, reviewMutantScanner=None,
		createRunner=None, mergeOriginRunner=None, mergeRunner=None, factsRunner=None, localRunner=None, finishRunner=None,
		baseRefOf=None, flowModeOf=None, flowMode=None, fetch=None, committedSource=None, clock=None, mergeQueue=None,
		*, feature=False, hot=False, planned=False, inferredSpecPath=None, verifyScanner=None, epicPlan=None):
	"""Build one parent with shared worktree lifecycle and explicit flow-specific review routes."""
	values = roleBudgets(budgets)
	mergeSource = committedSource or change_source.CommittedSource(lambda cwd: merge_origin_node.mergedRefOf(cwd, baseRefOf))
	maxFollowUpCalls = config.driverValue("driver_minor_fix_followup_judge_calls_max_count")
	judgeRunner = flowJudgeNode(adapter, evidenceDir, values["flow-judge"])
	clock = clock or todayText
	if coverageScanner is None or crapJudge is None:
		raise ValueError("buildMinorFix needs coverageScanner and crapJudge")
	flowModeOf = flowModeOf or flowModeReader
	queueOf = (lambda state: mergeQueue) if mergeQueue is not None else (
		lambda state: merge_queue.queueOfMain(state["main_dir"]))

	def queued(node, inStage=always):
		return queuedNode(node, queueOf, flowModeOf, inStage)

	def leaving(node):
		return leavingQueue(node, queueOf)

	from driver import feature_flow
	graph = StateGraph(feature_flow.FeatureState if feature or planned else MinorFixState)

	def addNode(name, node):
		graph.add_node(name, held(node) if name in UNTRACKED_NODES else tracked(name, node))
	addImplementation(addNode, queued, adapter, evidenceDir, values, baseRef, mergeSource,
		coverageScanner, crapJudge, staticScanner, securityScanner, redScanner, hot)
	addReview(addNode, queued, adapter, evidenceDir, values, baseRef, inferredSpecPath, mutationScanner, reviewMutantScanner)
	addWorktree(addNode, queued, leaving, createRunner, mergeOriginRunner, mergeRunner, factsRunner, localRunner,
		finishRunner, baseRef, baseRefOf, flowModeOf, flowMode, fetch, hot, epicPlan)
	addDecisions(addNode, leaving, judgeRunner, feature, maxFollowUpCalls, clock, hot)
	if feature or planned:
		feature_flow.addPlanning(graph, addNode, adapter, evidenceDir, values, judgeRunner, feature, epicPlan is not None)
	if feature:
		feature_flow.addFeatureNodes(graph, addNode, adapter, evidenceDir, values, judgeRunner, leaving, verifyScanner)
	else:
		addNode("verify_merge", verifyMergeNode(scanVerifyOfState))
	connectConflict(graph)
	connectLifecycle(graph, feature)
	connectParent(graph, feature, planned, hot)
	return graph.compile(checkpointer=checkpointer)


def addImplementation(addNode, queued, adapter, evidenceDir, values, baseRef, mergeSource,
		coverageScanner, crapJudge, staticScanner, securityScanner, redScanner, hot):
	from driver import hot_fix
	from driver.implementation import buildImplementation
	factsFile = os.path.join(evidenceDir, config.driverValue("driver_minor_fix_facts_file_name"))
	if staticScanner is None:
		def staticScanner(cwd):
			return static_gate.scanStatic(cwd, factsFile=factsFile)
	securityScanner = securityScanner or security_gate.scanChanges
	redScanner = redScanner or scanRedOfTopic
	if hot:
		checks = [securityGateNode(securityScanner), staticBranchNode(staticScanner, factsFile),
			coverageGateNode(given_programs.giving(coverageScanner, coverage_gate.errorResult, baseRef)), crapGateNode(crapJudge)]
		child = hot_fix.buildWorker(adapter, evidenceDir, values, baseRef, checks)
		developer = hot_fix.workerNode(adapter, evidenceDir, values[hot_fix.WORKER])
		qa = hot_fix.conflictQa(developer)
	else:
		child = buildImplementation(adapter, evidenceDir, coverageScanner, crapJudge, staticScanner=staticScanner,
			securityScanner=securityScanner, redScanner=redScanner, baseRef=baseRef, budgets=values)
		qa = consumesDecision(qaNode(adapter, evidenceDir, values["qa"]))
		developer = consumesDecision(roleNode("developer", adapter, evidenceDir, values["developer"], developerPromptOf))
	scanners = (securityScanner, staticScanner, coverageScanner)
	security, static, coverage = onContent(*scanners, committed=False, baseRef=baseRef)  # a conflict round: the merge is not committed yet
	addNode("qa_snapshot", roleSnapshotNode())
	addNode("qa", qa)
	addNode("qa_guard", roleCompareNode(hot_fix.WORKER if hot else "qa"))
	addNode("implementation", implementationNode(child))
	addNode("qa_start", startNode)
	addConflictQaGates(addNode, queued, securityGateNode(security), staticScanner, factsFile, hot)
	addNode("qa_join", fanOutJoin(QA_BRANCHES, QA_FANOUT))
	addNode("developer_snapshot", roleSnapshotNode())
	addNode("developer", developerNode(developer))
	addNode("developer_guard", roleCompareNode(hot_fix.WORKER if hot else "developer"))
	addNode("dev_start", startNode)
	addNode("security_dev", branchOf("security-dev", queued(securityGateNode(security), inConflict)))
	addNode("static_dev", branchOf("static-dev", queued(staticBranchNode(static, factsFile), inConflict)))
	addNode("coverage_gate", branchOf("coverage-dev", queued(coverageGateNode(coverage), inConflict)))
	addNode("dev_join", fanOutJoin(DEVELOPER_BRANCHES))
	addNode("crap_gate", queued(crapGateNode(crapJudge), inConflict))
	addMergeGates(addNode, queued, mergeSource, onContent(*scanners, committed=True, baseRef=baseRef), crapJudge, factsFile)


def addConflictQaGates(addNode, queued, security, staticScanner, factsFile, hot):
	"""The QA gates of a conflict round judge the test files only, as the implementation child's do: a round sent back to qa
	can't repair the implementation, and the developer's gates judge the whole merge next. A hot fix's worker owns every file."""
	from driver.implementation import TestSource
	if not hot:
		security = committedNode(TestSource(), security)
		staticScanner = static_gate.forTests(staticScanner)
	static = tested_content.scanning(staticScanner, partial(static_gate.StaticResult, STATUS_ERROR))
	addNode("security_qa", branchOf("security-qa", queued(security, inConflict)))
	addNode("static_qa", branchOf("static-qa", queued(staticBranchNode(static, factsFile), inConflict)))


def onContent(securityScanner, staticScanner, coverageScanner, committed, baseRef=None):
	"""The three scanners, each run on an export of the content it judges (tested_content.py)."""
	return (tested_content.scanning(securityScanner, partial(security_gate.SecurityResult, STATUS_ERROR), committed),
		tested_content.scanning(staticScanner, partial(static_gate.StaticResult, STATUS_ERROR), committed),
		tested_content.scanning(coverageScanner, coverage_gate.errorResult, committed, runsTests=True, baseRef=baseRef))


def addMergeGates(addNode, queued, mergeSource, scanners, crapJudge, factsFile):
	"""The gates over the commits of the branch, after a merge moved HEAD."""
	security, static, coverage = scanners
	addNode("merge_start", queued(startNode))
	addNode("merge_security", branchOf("security-merge", queued(committedNode(mergeSource,
		securityGateNode(security)))))
	addNode("merge_static", branchOf("static-merge", queued(committedNode(mergeSource, staticBranchNode(static,
		factsFile)))))
	addNode("merge_coverage", branchOf("coverage-merge", queued(committedNode(mergeSource,
		coverageGateNode(coverage)))))
	addNode("merge_dev_join", fanOutJoin(MERGE_DEV_BRANCHES))
	addNode("merge_crap", queued(crapGateNode(crapJudge)))


def addReview(addNode, queued, adapter, evidenceDir, values, baseRef, inferredSpecPath, mutationScanner, reviewMutantScanner):
	from driver import feature_flow
	failed = partial(mutation_gate.MutationResult, STATUS_ERROR)
	mutationScanner = tested_content.scanning(mutationScanner or topic_language.scanningIn(mutation_gate.scanChanges, failed, baseRef),
		failed, committed=True, runsTests=True, baseRef=baseRef)
	reviewMutantScanner = tested_content.scanning(
		reviewMutantScanner or topic_language.scanningIn(mutation_gate.scanMutants, failed, baseRef), failed, committed=True,
		runsTests=True, baseRef=baseRef)
	greenScanner = tested_content.scanning(greenScannerOfTopic(baseRef), partial(green_proof.ProofResult, STATUS_ERROR),
		committed=True, runsTests=True, ownCopy=True)
	addNode("mutation_gate", queued(mutation_gate.skippingJudged(mutationGateNode(mutationScanner)), owedMerge))
	reviewer = codeReviewerNode(adapter, evidenceDir, values["code-reviewer"], baseRef=baseRef, specPath=inferredSpecPath)
	review = feature_flow.boundedReview(reviewNode(reviewer)) if inferredSpecPath else reviewNode(withFixRequest(reviewer))
	addNode("code_reviewer", consumesDecision(queued(review, owedMerge)))
	addNode("review_mutant", queued(reviewMutantRouteNode(mutation_gate.skippingJudged(reviewMutantGateNode(reviewMutantScanner,
		greenScanner))), owedMerge))


def hotConflictNext(state):
	"""One worker handles all routed files in a single conflict round."""
	return {"merge_next": ROLE_DEVELOPER if state.get("merge_pending") else "", "merge_pending": []}


def addWorktree(addNode, queued, leaving, createRunner, mergeOriginRunner, mergeRunner, factsRunner, localRunner,
		finishRunner, baseRef, baseRefOf, flowModeOf, flowMode, fetch, hot, epicPlan):
	addNode("create_worktree", create_worktree_node.makeCreateWorktreeNode(createRunner, fetch, flowMode))
	addNode("plan_setup", worktree_life.makePlanNode(epicPlan))
	addNode("todo_write", todo_node.makeTodoNode(removePlan=epicPlan is None))
	addNode("merge_origin", queued(worktree_life.mergedHeadStage(worktree_life.mergeOriginStage(
		merge_origin_node.makeMergeOriginNode(mergeOriginRunner or git.git, baseRefOf, fetch, flowMode)))))
	addNode("conflict_route", queued(worktree_life.conflictStage(merge_origin_node.makeConflictRouteNode(baseRef))))
	addNode("conflict_next", queued(worktree_life.conflictNext if not hot else hotConflictNext))
	addNode("merge_complete", queued(worktree_life.mergedHeadStage(worktree_life.mergeCompleteStage(
		merge_origin_node.makeMergeCompleteNode(mergeRunner or git.git)))))
	addNode("mode_check", queued(worktree_life.makeModeNode(flowModeOf)))  # not "flow_mode": a state key of the same name
	addNode(environment_node.NODE, queued(environment_node.makeGateNode(baseRef)))
	addNode("facts", queued(local_merge_node.makeFactsNode(factsRunner)))
	addNode("local_merge", queued(planGuard(local_merge_node.makeMergeNode(localRunner, flowModeOf),
		"merge_status", local_merge_node.ERROR)))
	addNode("pr_wait", worktree_life.prWaitNode)
	addNode("finish_worktree", leaving(planGuard(finish_worktree_node.makeFinishWorktreeNode(finishRunner, fetch, flowMode,
		recorder=run_cost.recordRun), "finish_status", finish_worktree_node.ERROR)))


def connectConflict(graph):
	graph.add_edge("qa_snapshot", "qa")
	graph.add_conditional_edges("qa", afterQa, ["qa_guard", "judge"])
	graph.add_conditional_edges("qa_guard", afterGuard("conflict_next"), ["conflict_next", "judge"])
	graph.add_edge("qa_start", "security_qa")
	graph.add_edge("qa_start", "static_qa")
	graph.add_edge(["security_qa", "static_qa"], "qa_join")
	graph.add_conditional_edges("qa_join", afterFanOut("dev_start", "count_to_qa"), ["dev_start", "count_to_qa", "judge"])
	graph.add_edge("developer_snapshot", "developer")
	graph.add_conditional_edges("developer", afterDeveloper, ["developer_guard", "judge"])
	graph.add_conditional_edges("developer_guard", afterGuard("dev_start"), ["dev_start", "conflict_next", "judge"])
	graph.add_edge("dev_start", "security_dev")
	graph.add_edge("dev_start", "static_dev")
	graph.add_edge("dev_start", "coverage_gate")
	graph.add_edge(["security_dev", "static_dev", "coverage_gate"], "dev_join")
	graph.add_conditional_edges("dev_join", afterFanOut("crap_gate", "count_to_developer"),
		["crap_gate", "count_to_developer", "judge"])
	graph.add_conditional_edges("crap_gate", afterCrap, ["merge_complete", "count_to_qa_only", "judge"])
	graph.add_edge("merge_start", "merge_security")
	graph.add_edge("merge_start", "merge_static")
	graph.add_edge("merge_start", "merge_coverage")
	graph.add_edge(["merge_security", "merge_static", "merge_coverage"], "merge_dev_join")
	graph.add_conditional_edges("merge_dev_join", afterMergeDev, ["merge_crap", "count_to_developer", "judge"])
	graph.add_conditional_edges("merge_crap", afterCrap, ["mutation_gate", "count_to_qa_only", "judge"])


def connectLifecycle(graph, feature):
	graph.add_conditional_edges("merge_origin", afterMergeOrigin, ["merge_start", "mode_check", "conflict_route", "judge"])
	graph.add_conditional_edges("conflict_route", afterConflictRoute, ["conflict_next", "judge"])
	graph.add_conditional_edges("conflict_next", afterConflictNext, ["developer_snapshot", "qa_snapshot", "qa_start"])
	graph.add_conditional_edges("merge_complete", afterMergeComplete, ["merge_start", "judge"])
	if not feature:
		graph.add_conditional_edges("mode_check", afterFlowMode, ["verify_merge", "needs_decision"])
		graph.add_conditional_edges("verify_merge", afterVerifyMerge, [environment_node.NODE, "judge"])
	graph.add_conditional_edges(environment_node.NODE, afterEnvironment, ["facts", "pr_wait", "judge_route", "needs_decision"])
	graph.add_edge("facts", "local_merge")
	graph.add_conditional_edges("local_merge", afterLocalMerge, ["finish_worktree", "judge", "needs_decision"])
	graph.add_conditional_edges("pr_wait", afterPrWait, ["finish_worktree", "judge"])
	graph.add_conditional_edges("finish_worktree", afterFinish, ["todo_write", "judge"])
	graph.add_conditional_edges("todo_write", afterTodoWrite, [END, "needs_decision"])
	graph.add_conditional_edges("count_to_qa", afterCount("qa_snapshot"), ["qa_snapshot", "implementation", "judge"])
	graph.add_conditional_edges("count_to_qa_only", afterCount("qa_snapshot"), ["qa_snapshot", "implementation", "judge"])
	graph.add_conditional_edges("count_to_developer", afterCount("developer_snapshot"), ["developer_snapshot", "implementation", "judge"])


def connectParent(graph, feature, planned, hot):
	from driver import feature_flow
	graph.add_edge(START, "create_worktree")
	graph.add_conditional_edges("create_worktree", afterCreate, ["plan_setup", "needs_decision"])
	if feature:
		feature_flow.connectReview(graph)
	else:
		if not planned:
			graph.add_conditional_edges("plan_setup", afterPlan, ["implementation", "judge"])
		graph.add_conditional_edges("implementation", afterImplementation,
			["mutation_gate", "merge_start", "judge", "needs_decision"])
		graph.add_conditional_edges("code_reviewer", afterReview, ["review_mutant", "judge_route", "review_followups", "judge"])
		graph.add_conditional_edges("judge_route", afterJudgeRoute,
			["count_to_qa", "count_to_qa_only", "count_to_developer", "merge_origin", "needs_decision"])
		graph.add_conditional_edges("review_mutant", afterReviewMutant, ["merge_origin", "judge_route", "judge"])
	graph.add_conditional_edges("mutation_gate", afterMutation, ["code_reviewer", "judge"])
	graph.add_conditional_edges("review_followups", afterFollowUps,
		["review_mutant", "count_to_qa", "count_to_developer", "needs_decision"])
	connectDecisions(graph, feature, planned, hot)


def connectDecisions(graph, feature, planned, hot):
	from driver import feature_flow
	excluded = {"verify_merge"} if feature else set()
	targets = set(JUDGE_ROUTE_TARGETS) - excluded
	graph.add_conditional_edges("judge", afterJudge, sorted(targets))
	returns = STOP_RETURN | feature_flow.RETURNS if feature else STOP_RETURN
	if planned:
		returns = returns | feature_flow.PLANNING_RETURNS
	repairs = {"count_to_qa_only", "count_to_developer"}
	graph.add_conditional_edges("needs_decision", afterDecision(hot),
		sorted(({target for target, _ in returns.values()} | repairs | {environment_node.NODE}) - excluded))


def addDecisions(addNode, leaving, judgeRunner, feature, maxFollowUpCalls, clock, hot):
	maxJudgeCalls = judgeBound(feature, BLOCKED_KIND)[1]
	routeCounter, maxRouteCalls = judgeBound(feature, ROUTE_KIND)
	addNode("count_to_qa", leaving(countTo(["qa", "developer"])))
	addNode("count_to_qa_only", leaving(countTo(["qa"])))
	addNode("count_to_developer", leaving(countTo(["developer"])))
	addNode("judge", leaving(judgeNode(judgeRunner, maxJudgeCalls)))
	addNode("judge_route", leaving(judgeRouteNode(judgeRunner, maxRouteCalls, clock, routeCounter)))
	addNode("review_followups", consumesDecision(followUpNode(judgeRunner, maxFollowUpCalls, clock)))
	addNode("needs_decision", leaving(decisionNodeOf(interruptNode("needs-decision", describeStop(hot),
		structuredAnswers(hot)), hot)))
