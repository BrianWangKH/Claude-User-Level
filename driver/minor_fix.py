"""The minor-fix graph, assembled from the node kinds, one run per topic's worktree life (create to finish):
create worktree -> plan (copy, verify flags) -> qa (test first) -> qa guard -> red check (first qa rounds only)
-> [security || static over qa's tests] -> script commit
-> developer -> developer guard -> [security || static || coverage] -> [CRAP || mutation, recorded] -> script commit
-> code reviewer -> (approval: review mutants; findings: flow judge route) -> survivors and reviewer mutants: flow judge route
-> qa and/or developer (qa alone skips the developer) -> the gates again
-> merge origin -> (conflict: route -> developer and/or qa -> the gates again -> merge complete)
-> flow mode: local: local merge | pr: wait for the person's "merged" -> finish worktree -> todo write (the recorded
todo items to <main>/plans/todo.md, then the topic's plan is deleted) -> END.
An approval with the reviewer's pending follow-up items goes to the follow-up judge first (followUpNode) before the review mutants.
Every stop (needs_decision) waits for the person. The answer returns the run to the step it stopped at (STOP_RETURN, by last_node):
a role's step gets the answer in its prompt (person_decision, cleared once that role's node has run), a script step reruns with no
words (no role works it). The counters that are over their bounds are reset by the answer (boundsReset), so the run can go on;
every loop stays bounded, and a stop that comes again asks again.
A merge that moved HEAD (merged, or merge complete) owes the gates and the code reviewer on the merge commit, over the branch's
committed changes (change_source.CommittedSource: merge-base of the target and HEAD to HEAD):
merge gates [security || static || coverage] -> [crap || mutation] -> code reviewer -> review mutants -> merge origin (up to
date) -> flow mode. While that is owed, a round's commit goes to the merge gates before the reviewer. A block goes back to the
developer; a review finding goes to qa or the developer.
A merge-conflict round runs the gates (no commit) and completes the merge through merge_complete; the commit nodes are skipped.
A local-mode run queues (merge_queue.py) before its merge stage: only the queue's head runs merge_origin, the post-merge gates,
the reviewer and the local merge; a run that leaves the stage (a stop, a return to a round, the finish) leaves the queue.
Each role runs between a role-guard snapshot and compare: qa may change only tests, the developer may not change tests.
Every gate runs before the commit it guards, on the uncommitted change (security and static read the worktree's changes).

A fan-out is LangGraph's parallel branches joined by a join node. Each branch writes only its own entry of branch_results
(a dict with a merge reducer), so no two parallel nodes write one state key. The join waits for every branch, merges their
other keys into the state, and routes by the worst branch: any error (a branch that reported nothing included) goes to the
flow judge, else any block counts a failed round with all the blocks' messages, else the fan-out passes. The CRAP and
mutation branches are recorded: their block passes the join (crap_report, mutation_survivors, mutation_results keep the
text) and never counts a round or reaches the developer.

A findings review (CHANGES REQUESTED) and the survivors of the mutation gate or of the reviewer's mutants go to the flow judge
(judge_route, kind route): must-fix qa -> qa (count_to_qa_only: the developer is skipped after qa's commit, and the gates
run again), must-fix qa and developer -> qa then developer, must-fix developer -> developer. Survivors judged none or
todo only are accepted (the merge goes on). A findings review judged none or todo only goes on, and its overruled finding is kept as a note (the judge never
passes a review). Gate blocks of the developer's gates (security, static, coverage) and the qa gates still count a round. A blocked stop is judged first (the blocked kind):
the judge can route a must-fix to qa or developer, or it leaves the stop to the person (ask-user, clear, an error, or the
judge-call bound reached). A verdict with only todo lines defers its items (deferralOf): the blocked role runs again with them
deferred and the gates run after its run; a verdict again on a deferred item is the person's. The judge never passes a gate or the review.
A gate that errors, a role report that is not DONE, a commit that did not commit, a guard alert or error, and a review
with no clear answer all stop at the judge. An error is never a pass.

The reviewer's follow-up and needs-decision items (FOLLOW-UP and NEEDS-DECISION header lines) are kept as pending items in
followup_items across rounds, and never route a round. An approval with pending items goes to followUpNode: one flow-judge
call for all of them (its own bound), each answered todo (recorded, the run goes on), must-fix (to its role) or ask-user (the
person). A finished topic (finish_worktree removed it) appends its recorded todo items to <main>/plans/todo.md (todo_node).
"""

import datetime
import os
from typing import Annotated, TypedDict

from langgraph.graph import END, START, StateGraph

from driver import (change_source, config, create_worktree_node, finish_worktree_node, git, local_merge_node, merge_checks, merge_git,
	merge_origin_node, merge_queue, mutation_gate, project_test_command, red_check, role_guard, run_cost, security_gate, static_gate,
	todo_node, verify_gate, worktree_life)
from driver.adapter import STATUS_DONE
from driver.budgets import roleBudgets
from driver.code_reviewer_node import APPROVED, FINDINGS, codeReviewerNode
from driver.commit_node import COMMITTED
from driver.flow_judge_node import ASK_USER, CLEAR, MUST_FIX, TODO, TODO_ONLY, flowJudgeNode, followUpNode
from driver.nodes import (coverageGateNode, crapGateNode, interruptNode, mutationGateNode, personDecisionOf, redCheckNode,
	planGuard, reviewMutantGateNode, roleCompareNode, roleNode, roleSnapshotNode, scriptCommitNode, securityGateNode, staticGateNode)
from driver.qa_node import DONE as QA_DONE, qaNode
from driver.red_cases import redCasesNode

BLOCKED_KIND = "blocked"  # the escalation of a blocked or failed role (agents/flow-judge.md)
ROUTE_KIND = "route"  # the review's findings and the survivors: the judge routes them to qa, the developer or both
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
QA_BRANCHES = ("security-qa", "static-qa")
DEVELOPER_BRANCHES = ("security-dev", "static-dev", "coverage-dev")
CRAP_BRANCHES = ("crap", "mutation")
MERGE_DEV_BRANCHES = ("security-merge", "static-merge", "coverage-merge")  # the merge gates, as the developer's round runs them
MERGE_CRAP_BRANCHES = ("crap-merge", "mutation-merge")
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
	run: str
	role_budgets: dict  # resolved once at start and retained in the LangGraph checkpoint
	cwd: str
	plan: str  # the feature (minor fix) plan path, relative to the worktree: the flow judge reads it
	test_plan: str  # the test plan path the qa node reads (the minor fix's plan file), relative to the worktree
	failed_rounds: int
	message: str
	round_message: str  # the message a qa round carries to the developer (qa's commit and guard clear message)
	report: dict
	gate: dict
	commit: str
	commit_status: str
	outcome: str
	decision: str
	decision_kind: str  # the flow judge's decision kind, always BLOCKED_KIND here
	judge_calls: int  # flow-judge calls made in this run (bounded by driver_minor_fix_judge_calls_max_count)
	flow_judge_outcome: str  # ask-user, must-fix, clear, error, or JUDGE_LIMIT
	qa_outcome: str
	role_snapshot: dict
	role_guard_outcome: str
	role_guard_reminders: list
	developer_ran: bool  # set once the developer role has run: the red check is for the qa rounds before it
	qa_only: bool  # this round is qa's alone (after the developer ran once): the developer is skipped, the round commits no impl
	red_check_files: list  # qa's test files of the uncommitted change (red_cases.py)
	red_check_cases: list  # the pytest node ids of qa's added or changed tests (red_cases.py)
	red_check_passing: list  # the cases that pass on the base commit (a red-check block only)
	branch_results: Annotated[dict, mergeSessions]  # branch name -> the update of that parallel gate branch
	fanout_outcome: str  # the worst branch of the last fan-out: pass, block or error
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
	crap_report: str  # the CRAP gate's recorded block text (never a developer message; the code reviewer and the judge read it)
	route_roles: list  # the roles the round that is entered must run: ["qa"] skips the developer after qa; [] or both runs all
	review_mutants: list  # the code reviewer's mutants (code_reviewer_node); [] when none
	review_mutation: dict  # the review-mutant gate's result: status, message, survivors (its own key, never the gate's)
	main_dir: str  # the main checkout: create_worktree runs there, the merge and finish keys read it
	branch: str  # the topic's branch (type/scope/topic)
	target: str  # the target branch argument of create_worktree (absent or empty: the configured one)
	topic: str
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
	finish_status: str  # removed, not_ready, skipped or error (finish_worktree_node)
	branch_cleanup_hint: str
	cost_status: str  # recorded or error: the run's cost record (finish_worktree_node.costUpdate); the finish result is never changed by it
	cost_message: str  # the recorded totals, or the reason the record failed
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
	person_review_lifted: dict  # the held content the person approved (merge_checks.personReviewOf); a change holds again


def promptOf(state):
	return personDecisionOf(f"Run {state['run']}, round {state.get('failed_rounds', 0)}.\n{state.get('message', '')}".rstrip(), state)


def developerPromptOf(state):
	"""The developer's prompt: promptOf, the project test command line (project_test_command), and the last-turn instruction
	to write the PR description (file name from config)."""
	instruction = config.driverValue("driver_developer_pr_description_text")
	testLine = project_test_command.testCommandLine(state["cwd"])
	return f"{promptOf(state)}\n{testLine}\n{instruction.format(file=config.driverValue('driver_pr_description_file'))}"


def developerNode(role):
	def node(state):
		update = role(state)
		status = update.get("report", {}).get("STATUS")
		if status != STATUS_DONE and "message" not in update:
			update = {**update, "message": f"developer STATUS: {status or 'missing'}"}
		return {**update, "developer_ran": True, "qa_only": False}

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


def fanOutJoin(names, recorded=()):
	"""The join of a fan-out: it waits for every named branch (an edge from all of them), merges the branches' keys except gate
	and message into the state, takes the coverage gate as the state's gate, and routes by the worst branch (fanout_outcome).
	The message joins the text of every block and error, so a counted round or the flow judge sees all findings at once.
	A block of a recorded branch is no block: its text is kept in its own state key (crap_report, mutation_survivors) and the
	fan-out passes, so the round goes on to the commit and the reviewer. Errors are never recorded."""
	def node(state):
		results = state.get("branch_results") or {}
		update, texts, outcome, gate = {}, [], FANOUT_PASS, None
		for name in names:
			branch = results.get(name)
			if branch is None:
				texts.append(config.driverValue("driver_minor_fix_fanout_missing_text").format(name=name))
				outcome = FANOUT_ERROR
				continue
			branchGate = branch.get("gate") or {}
			branchOutcome = GATE_FANOUT.get(branchGate.get("status"), FANOUT_ERROR)
			if name in recorded and branchOutcome == FANOUT_BLOCK:
				branchOutcome = FANOUT_PASS
			if branchOutcome != FANOUT_PASS:
				texts.append(branchGate.get("message") or name)
			if FANOUT_SEVERITY[branchOutcome] > FANOUT_SEVERITY[outcome]:
				outcome = branchOutcome
			update.update({key: value for key, value in branch.items() if key not in ("gate", "message")})
			if branchGate.get("name") == COVERAGE_GATE:
				gate = branchGate
		if gate is not None:
			update["gate"] = gate
		return {**update, "message": "\n".join(text for text in texts if text), "fanout_outcome": outcome}

	return node


def startNode(state):
	"""The pass-through before a fan-out: an edge to each branch from here, so every branch starts together."""
	return {}


def restoreMessage(state):
	"""The qa round's findings text back in message for the developer (qa's commit and guard clear it)."""
	return {"message": state.get("round_message", "")}


def countTo(roles):
	"""One failed round: counts it, keeps the message the next role of that round reads, and sets the roles the round runs
	(route_roles): the round after qa runs the developer unless the roles are qa alone."""
	def node(state):
		return {"failed_rounds": state.get("failed_rounds", 0) + 1, "round_message": state.get("message", ""),
			"route_roles": list(roles)}

	return node


def afterQa(state):
	return "qa_guard" if state.get("qa_outcome") == QA_DONE else "judge"


def afterQaGuard(state):
	"""After qa's guard: the red check runs until the developer has run (its qa rounds are the first ones), and on every qa round
	that fixes a code bug the review found (review_outcome findings: its tests must fail on the current code). A survivor's or a
	verifier's test round is not red-checked: its tests pass on the current code by design, and the mutants run again after
	the commit. In a merge stage the next conflicted role runs instead (conflict_next)."""
	if state.get("role_guard_outcome") not in GUARD_PASSED:
		return "judge"
	if state.get("merge_stage"):
		return "conflict_next"
	reviewFix = state.get("review_outcome") == FINDINGS
	return "red_cases" if reviewFix or not state.get("developer_ran") else "qa_start"


def afterCreate(state):
	"""The worktree is made (created) before anything else; any other create result goes to the judge."""
	return "plan_setup" if state.get("create_status") == WORKTREE_CREATED else "judge"


def afterPlan(state):
	return "qa_snapshot" if state.get("plan_status") == PLAN_OK else "judge"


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


def afterRoundCommit(state):
	"""After a round's commit: while a merge owes the merge gates they run first, else the code reviewer; no commit is the
	judge's."""
	if state.get("commit_status") != COMMITTED or not state.get("commit"):
		return "judge"
	return "merge_start" if state.get("merge_rerun_due") else "code_reviewer"


def committedNode(source, node):
	"""node run under the committed change source: every gate it calls reads its file list and range from source (the merge
	stage), never the worktree's uncommitted change."""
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
	if status in ("pass", "skipped"):
		return "facts" if state.get("flow_mode") == LOCAL_MODE else "pr_wait"
	return "judge"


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


def afterRedCases(state):
	return "red_check" if state.get("red_check_cases") else "judge"


def afterGuard(next_):
	"""A passed guard goes to next_, or in a merge stage to the next conflicted role."""
	def route(state):
		if state.get("role_guard_outcome") not in GUARD_PASSED:
			return "judge"
		return "conflict_next" if state.get("merge_stage") else next_

	return route


def afterDeveloper(state):
	return "developer_guard" if state.get("report", {}).get("STATUS") == STATUS_DONE else "judge"


def afterRedCheck(state):
	"""The red check's gate: pass or skipped goes on to the qa fan-out, a block goes back to qa (a qa-only round stays qa-only, so
	the developer still does not run after qa's commit), an error goes to the judge."""
	outcome = GATE_FANOUT.get((state.get("gate") or {}).get("status"), FANOUT_ERROR)
	if outcome == FANOUT_BLOCK:
		return "count_to_qa_only" if (state.get("route_roles") or []) == QA_ONLY else "count_to_qa"
	return {FANOUT_PASS: "qa_start"}.get(outcome, "judge")


def afterFanOut(next_, failed, mergeNext=None):
	"""The route of a join: pass goes to next_ (to mergeNext in a merge stage, when given), a block to failed (its counted
	round), an error to the judge."""
	def route(state):
		outcome = state.get("fanout_outcome")
		if outcome == FANOUT_PASS and mergeNext is not None and state.get("merge_stage"):
			return mergeNext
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
	a findings review is not routed, and the judge never passes a review, so it is the person's. Any other answer is the person's."""
	outcome = state.get("flow_judge_outcome")
	if outcome == MUST_FIX:
		roles = state.get("route_roles") or []
		if "qa" in roles:
			return "count_to_qa" if "developer" in roles else "count_to_qa_only"
		return "count_to_developer"
	if outcome in (CLEAR, TODO_ONLY):
		return "merge_origin"  # the flow judge decides: none or todo goes on (a findings review's overruled note is kept)
	return "needs_decision"


def afterQaCommit(state):
	"""After qa's commit: a qa-only round runs the gates again without the developer (dev_start); any other round goes to the
	developer (restore_message, its round message back in message). No commit is the judge's."""
	if state.get("commit_status") != COMMITTED or not state.get("commit"):
		return "judge"
	return "dev_start" if state.get("qa_only") else "restore_message"


def afterGatesJoin(state):
	"""The gates of a round after the developer's (CRAP and mutation, recorded): a qa-only round committed its tests alone, so it
	has no commit of its own and goes straight to the reviewer (or the merge's gates when HEAD moved); every other pass goes to the
	round's commit (afterFanOut); a merge stage goes to merge_complete."""
	route = afterFanOut("commit_round", "count_to_developer", mergeNext="merge_complete")(state)
	if route == "commit_round" and state.get("qa_only"):
		return "merge_start" if state.get("merge_rerun_due") else "code_reviewer"
	return route


def qaRoundOf(node):
	"""node, qa's commit: qa_only is set when this round sends the change to qa alone (route_roles is qa only) after the developer
	has run once; the developer is then skipped and the gates run again. The developer's node clears it."""
	def run(state):
		update = node(state)
		qaOnly = update.get("commit_status") == COMMITTED and bool(state.get("developer_ran")) and list(
			state.get("route_roles") or []) == QA_ONLY
		return {**update, "qa_only": qaOnly}

	return run


def blockedMaterialOf(state):
	"""The material of a blocked stop: its message, else its gate's message, else the no-reason text."""
	return state.get("message") or (state.get("gate") or {}).get("message") or config.driverValue("driver_minor_fix_no_reason_text")


def routeMaterialOf(state):
	"""The material of a route verdict: the review's findings text (message), the gate's survivors, the reviewer-added mutants'
	survivors (review_mutation) and the recorded CRAP report. The flow judge sees every recorded result it routes."""
	parts = [state.get("message") or ""]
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
UNTRACKED_NODES = ("judge", "judge_route", "needs_decision")  # they keep last_node: it names the step a stop is stuck at
ROLE_QA, ROLE_DEVELOPER, ROLE_CODE_REVIEWER, ROLE_FLOW_JUDGE = "qa", "developer", "code-reviewer", "flow-judge"
MERGE_MOVE_STEPS = ("merge_origin", "merge_complete")  # a stop there after a merge that moved HEAD owes the merge gates
# the stuck step (last_node of a stop) -> (the node the answer returns to, the role that works that step or None: a script step)
STOP_RETURN = {
	"create_worktree": ("create_worktree", None),
	"plan_setup": ("plan_setup", None),
	"qa": ("qa_snapshot", ROLE_QA),
	"qa_guard": ("qa_snapshot", ROLE_QA),
	"red_cases": ("red_cases", None),
	"red_check": ("red_check", None),
	"qa_join": ("qa_start", None),
	"commit_qa": ("commit_qa", None),
	"developer": ("developer_snapshot", ROLE_DEVELOPER),
	"developer_guard": ("developer_snapshot", ROLE_DEVELOPER),
	"dev_join": ("dev_start", None),
	"gates_join": ("crap_start", None),
	"commit_round": ("commit_round", None),
	"code_reviewer": ("code_reviewer", ROLE_CODE_REVIEWER),
	"review_mutant": ("review_mutant", None),
	"review_followups": ("review_followups", ROLE_FLOW_JUDGE),
	"merge_dev_join": ("merge_start", None),
	"merge_gates_join": ("merge_crap_start", None),
	"merge_origin": ("merge_origin", None),
	"conflict_route": ("conflict_route", None),
	"merge_complete": ("merge_complete", None),
	"mode_check": ("mode_check", None),
	"verify_merge": ("verify_merge", None),
	"local_merge": ("merge_origin", None),  # a hold approved: queue again, merge the target, the gates when it moved, then merge
	"pr_wait": ("pr_wait", None),
	"finish_worktree": ("finish_worktree", None),
	"todo_write": ("todo_write", None),
	"count_to_qa": ("qa_snapshot", ROLE_QA),
	"count_to_qa_only": ("qa_snapshot", ROLE_QA),
	"count_to_developer": ("developer_snapshot", ROLE_DEVELOPER),
}


# every node the judge's verdict can route to: a must-fix's count, a deferral's or an answer's return step, and the person's stop
JUDGE_ROUTE_TARGETS = sorted({target for target, _ in STOP_RETURN.values()}
	| {"merge_start", "count_to_qa", "count_to_qa_only", "count_to_developer", "needs_decision"})


def stopReturnOf(state):
	"""(node, role) the answer to the run's stop returns to: the step it stopped at (last_node). A stop at a merge step after a
	merge that moved HEAD is the bound on the owed merge gates: the gates run (merge_start), the merge is not repeated. A stop with
	no row is a defect of the graph and raises."""
	stuck = state.get(LAST_NODE_KEY)
	if stuck in MERGE_MOVE_STEPS and state.get("merge_status") == merge_origin_node.MERGED:
		return "merge_start", None
	if stuck not in STOP_RETURN:
		raise RuntimeError(f"no return step for a stop at {stuck!r} (STOP_RETURN)")
	return STOP_RETURN[stuck]


def boundsReset(state):
	"""The counters over their bounds, reset by the answer: each of them sends the next step to the person at once, so the run
	could not go on. After the reset each one counts up to its bound again, and then the run stops and asks again."""
	reset = {}
	if state.get("failed_rounds", 0) >= config.driverValue("driver_minor_fix_rounds_max_count"):
		reset["failed_rounds"] = 0
	if state.get("judge_calls", 0) >= config.driverValue("driver_minor_fix_judge_calls_max_count"):
		reset["judge_calls"] = 0
	if state.get("followup_judge_calls", 0) >= config.driverValue("driver_minor_fix_followup_judge_calls_max_count"):
		reset["followup_judge_calls"] = 0
	if state.get("merge_rerun_count", 0) > config.driverValue("driver_minor_fix_merge_moves_max_count"):
		reset["merge_rerun_count"] = 0
	return reset


def decisionNodeOf(answer):
	"""needs_decision: waits for the person (answer, the interrupt node), then sets what the answer does: the words for the stopped
	step's role (a script step gets none), the counters over their bounds reset, and, for a follow-up stop, the items the flow judge
	asked the person reopened (the flow judge decides them again, with the words)."""
	def node(state):
		_, role = stopReturnOf(state)  # raises before the wait when the stop has no return step
		update = answer(state)
		lifted = {}
		if state.get(LAST_NODE_KEY) == "local_merge" and state.get("merge_status") == local_merge_node.HELD \
				and update["decision"] == REVIEW_APPROVAL:
			lifted = {merge_checks.PERSON_REVIEW_KEY: merge_checks.personReviewOf(state)}  # the held content, as reviewed
		reopened = []
		if state.get(LAST_NODE_KEY) == "review_followups":
			reopened = [{**item, "decision": ""} for item in state.get("followup_items") or [] if item.get("decision") == ASK_USER]
		return {**update, **boundsReset(state), PERSON_DECISION_KEY: update["decision"] if role else "",
			"answers": state.get("answers", 0) + 1, **lifted, **({"followup_items": reopened} if reopened else {})}

	return node


def afterDecision(state):
	return stopReturnOf(state)[0]


def tracked(name, node):
	"""node, recording its name as last_node. A branch's update (branch_results) is left as it is: parallel branches write no
	shared key."""
	def run(state):
		update = node(state)
		if "branch_results" in update:
			return update
		return {**update, LAST_NODE_KEY: name}

	return run


def dropsApproval(node):
	"""node, a role's commit: new content, so the person's approval of a held merge is dropped and the hold asks again."""
	def run(state):
		update = node(state)
		if update.get("commit_status") == COMMITTED:
			return {**update, merge_checks.PERSON_REVIEW_KEY: None}
		return update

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
	return afterFanOut("merge_crap_start", "count_to_developer")(state)


def afterCount(target):
	"""A round over the bound goes to the judge, whose call bound then ends it with the person."""
	def route(state):
		return "judge" if state.get("failed_rounds", 0) >= config.driverValue("driver_minor_fix_rounds_max_count") else target

	return route


def judgeNode(judge, maxCalls, kind=BLOCKED_KIND, materialOf=blockedMaterialOf, deferrable=True):
	"""The flow judge with its call bound: over the bound the judge is not called and the stop goes to the person. The
	judge gets its decision kind and materialOf(state) as material. A blocked stop's todo-only verdict may defer (deferralOf);
	a route verdict never does (its step is not a blocked role's)."""
	def node(state):
		calls = state.get("judge_calls", 0)
		if calls >= maxCalls:
			return {"flow_judge_outcome": JUDGE_LIMIT}
		update = judge({**state, "decision_kind": kind, "message": materialOf(state)})
		if deferrable:
			update = deferralOf(state, update)
		return {**update, "judge_calls": calls + 1}

	return node


def overruledNotesOf(state, update, clock):
	"""The note of a findings review the flow judge overruled (none or todo): one item per review, its findings text (the
	review's message) and the judge's why: lines. Kind and key carry the review's number, so every round's note stays."""
	reasons = [line[len("why:"):].strip() for line in ((update.get("report") or {}).get("BODY") or "").splitlines()
		if line.startswith("why:")]
	return [todo_node.overruledItemOf(state.get("message") or "", reasons, state.get("review_count", 0), clock())]


def judgeRouteNode(judge, maxCalls, clock):
	"""The flow judge's route verdict on the review's findings and the survivors (kind route): its must-fix lines name the roles
	that run (route_roles, qa first); the verdict goes to afterJudgeRoute."""
	node = judgeNode(judge, maxCalls, kind=ROUTE_KIND, materialOf=routeMaterialOf, deferrable=False)

	def run(state):
		update = node(state)
		followups = list(update.get("followup_items") or [])
		overruled = state.get("review_outcome") == FINDINGS and update.get("flow_judge_outcome") in (CLEAR, TODO_ONLY)
		if overruled:
			followups += overruledNotesOf(state, update, clock)
		return {**update, "route_roles": routeRolesOf(update.get("message") or ""),
			**({"followup_items": followups} if followups else {}),
			**({"review_outcome": config.driverValue("driver_review_overruled_outcome")} if overruled else {})}

	return run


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
		PERSON_DECISION_KEY: config.driverValue("driver_blueprint_deferred_text").format(items="; ".join(texts))}


def redScannerOf(language):
	def scan(cwd, base, files, cases):
		return red_check.scanRed(cwd, base, files, cases, language)

	return scan


def mutationScannerOf(language):
	def scan(cwd, factsFile, coverageFile, seconds, workers):
		return mutation_gate.scanChanges(cwd, language, factsFile, coverageFile, seconds, workers)

	return scan


def reviewMutantScannerOf(language):
	def scan(cwd, mutants, seconds, workers):
		return mutation_gate.scanMutants(cwd, language, mutants, seconds, workers)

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


def buildMinorFix(adapter, evidenceDir, checkpointer, coverageScanner, crapJudge, baseRef=None, staticScanner=None,
		budgets=None, securityScanner=None, redScanner=None, mutationScanner=None, reviewMutantScanner=None,
		createRunner=None, mergeOriginRunner=None, mergeRunner=None, factsRunner=None, localRunner=None, finishRunner=None,
		baseRefOf=None, flowModeOf=None, flowMode=None, fetch=None, committedSource=None, clock=None, mergeQueue=None):
	"""adapter: a RoleRunner (or any object with runRole). evidenceDir: where the role evidence and the static gate's facts
	file go. coverageScanner: cwd -> a coverage result (coverage_gate.scanChanges with the language and report file bound).
	crapJudge: (factsPath, coveragePath, missing, derivesTargets, commandHint) -> a crap result (crap_gate.judgeCrap with the
	limits bound in). baseRef: the branch the topic was cut from (default: home.json). staticScanner: cwd -> StaticResult
	(default: static_gate.scanStatic with the facts file). budgets: {role: usd} injected per role (default: budgets.roleBudgets).
	securityScanner: cwd -> SecurityResult (default: security_gate.scanChanges). redScanner: (cwd, base, files, cases) ->
	RedResult (default: red_check.scanRed with the minor-fix language). mutationScanner: (cwd, facts, coverage, seconds,
	workers) -> MutationResult (default: mutation_gate.scanChanges). reviewMutantScanner: (cwd, mutants, seconds, workers)
	-> MutationResult (default: mutation_gate.scanMutants). All the defaults use the minor-fix language.
		The worktree life's runners (runner(cwd, *args, stdin=None), git.git by default): createRunner (create_worktree_node),
		mergeOriginRunner, mergeRunner (merge_complete), factsRunner and localRunner (merge_git), finishRunner
		(finish_worktree_node). baseRefOf: merge_origin's ref reader. flowModeOf: cwd -> "local", "pr" or None (default
		git.flowModeOf). flowMode and fetch: the origin fetch of the create, merge and finish steps (git.fetchBeforeWork).
		committedSource: the change source of the merge stage (change_source.CommittedSource; default: the branch's commits
		since merge-base(merged target, HEAD), the target read by merge_origin_node.mergedRefOf). The merge gates read the
		file list and the range from it; the pre-commit gates read the worktree's uncommitted change.
		clock: () -> the date text stamped on each follow-up decision (default: today's date, YYYY-MM-DD).
		mergeQueue: the main checkout's merge queue (merge_queue.MergeQueue; default: the queue of the state's main_dir). A
		local-mode run queues before its merge stage and only the head runs that stage (queuedNode, leavingQueue).
	"""
	values = roleBudgets(budgets)
	mergeSource = committedSource or change_source.CommittedSource(lambda cwd: merge_origin_node.mergedRefOf(cwd, baseRefOf))
	maxJudgeCalls = config.driverValue("driver_minor_fix_judge_calls_max_count")
	maxFollowUpCalls = config.driverValue("driver_minor_fix_followup_judge_calls_max_count")
	judgeRunner = flowJudgeNode(adapter, evidenceDir, values["flow-judge"])
	clock = clock or todayText
	if coverageScanner is None or crapJudge is None:
		raise ValueError("buildMinorFix needs coverageScanner and crapJudge")
	language = config.driverValue("driver_minor_fix_coverage_language")
	profile = config.loadJson("home.json")["toolchains"]["languages"].get(language, {})
	factsFile = os.path.join(evidenceDir, config.driverValue("driver_minor_fix_facts_file_name"))
	if staticScanner is None:
		staticScanner = lambda cwd: static_gate.scanStatic(cwd, factsFile=factsFile)  # noqa: E731
	securityScanner = securityScanner or security_gate.scanChanges
	redScanner = redScanner or redScannerOf(language)
	mutationScanner = mutationScanner or mutationScannerOf(language)
	reviewMutantScanner = reviewMutantScanner or reviewMutantScannerOf(language)
	flowModeOf = flowModeOf or flowModeReader
	queueOf = (lambda state: mergeQueue) if mergeQueue is not None else (
		lambda state: merge_queue.queueOfMain(state["main_dir"]))

	def queued(node, inStage=always):
		return queuedNode(node, queueOf, flowModeOf, inStage)

	def leaving(node):
		return leavingQueue(node, queueOf)

	graph = StateGraph(MinorFixState)

	def addNode(name, node):
		graph.add_node(name, node if name in UNTRACKED_NODES else tracked(name, node))
	addNode("qa_snapshot", roleSnapshotNode())
	addNode("qa", consumesDecision(qaNode(adapter, evidenceDir, values["qa"])))
	addNode("qa_guard", roleCompareNode("qa"))
	addNode("red_cases", redCasesNode(profile.get("extensions", [])))
	addNode("red_check", redCheckNode(redScanner, baseRef=baseRef))
	addNode("qa_start", startNode)
	addNode("security_qa", branchOf("security-qa", queued(securityGateNode(securityScanner), inConflict)))
	addNode("static_qa", branchOf("static-qa", queued(staticBranchNode(staticScanner, factsFile), inConflict)))
	addNode("qa_join", fanOutJoin(QA_BRANCHES))
	addNode("commit_qa", qaRoundOf(dropsApproval(scriptCommitNode(node="commit_qa"))))
	addNode("restore_message", restoreMessage)
	addNode("developer_snapshot", roleSnapshotNode())
	addNode("developer", consumesDecision(developerNode(roleNode("developer", adapter, evidenceDir, values["developer"],
		developerPromptOf))))
	addNode("developer_guard", roleCompareNode("developer"))
	addNode("dev_start", startNode)
	addNode("security_dev", branchOf("security-dev", queued(securityGateNode(securityScanner), inConflict)))
	addNode("static_dev", branchOf("static-dev", queued(staticBranchNode(staticScanner, factsFile), inConflict)))
	addNode("coverage_gate", branchOf("coverage-dev", queued(coverageGateNode(coverageScanner), inConflict)))
	addNode("dev_join", fanOutJoin(DEVELOPER_BRANCHES))
	addNode("crap_start", startNode)
	addNode("crap_gate", branchOf("crap", queued(crapGateNode(crapJudge), inConflict)))
	addNode("mutation_gate", branchOf("mutation", queued(mutation_gate.skippingJudged(mutationGateNode(mutationScanner)), inConflict)))
	addNode("gates_join", fanOutJoin(CRAP_BRANCHES, recorded=CRAP_BRANCHES))
	addNode("commit_round", dropsApproval(scriptCommitNode(node="commit_round")))
	addNode("code_reviewer", consumesDecision(queued(reviewNode(codeReviewerNode(adapter, evidenceDir, values["code-reviewer"],
		baseRef=baseRef)), owedMerge)))
	addNode("review_mutant", queued(reviewMutantRouteNode(mutation_gate.skippingJudged(reviewMutantGateNode(reviewMutantScanner))), owedMerge))
	addNode("merge_start", queued(startNode))
	addNode("merge_security", branchOf("security-merge", queued(committedNode(mergeSource,
		securityGateNode(securityScanner)))))
	addNode("merge_static", branchOf("static-merge", queued(committedNode(mergeSource, staticBranchNode(staticScanner,
		factsFile)))))
	addNode("merge_coverage", branchOf("coverage-merge", queued(committedNode(mergeSource,
		coverageGateNode(coverageScanner)))))
	addNode("merge_dev_join", fanOutJoin(MERGE_DEV_BRANCHES))
	addNode("merge_crap_start", startNode)
	addNode("merge_crap", branchOf("crap-merge", queued(committedNode(mergeSource, crapGateNode(crapJudge)))))
	addNode("merge_mutation", branchOf("mutation-merge", queued(committedNode(mergeSource,
		mutation_gate.skippingJudged(mutationGateNode(mutationScanner))))))
	addNode("merge_gates_join", fanOutJoin(MERGE_CRAP_BRANCHES, recorded=MERGE_CRAP_BRANCHES))
	addNode("count_to_qa", leaving(countTo(["qa", "developer"])))
	addNode("count_to_qa_only", leaving(countTo(["qa"])))
	addNode("count_to_developer", leaving(countTo(["developer"])))
	addNode("judge", leaving(judgeNode(judgeRunner, maxJudgeCalls)))
	addNode("judge_route", leaving(judgeRouteNode(judgeRunner, maxJudgeCalls, clock)))
	addNode("review_followups", consumesDecision(followUpNode(judgeRunner, maxFollowUpCalls, clock)))
	addNode("todo_write", todo_node.makeTodoNode())
	addNode("needs_decision", leaving(decisionNodeOf(interruptNode("needs-decision"))))
	addNode("create_worktree", create_worktree_node.makeCreateWorktreeNode(createRunner, fetch, flowMode))
	addNode("plan_setup", worktree_life.makePlanNode())
	addNode("merge_origin", queued(worktree_life.mergedHeadStage(worktree_life.mergeOriginStage(
		merge_origin_node.makeMergeOriginNode(mergeOriginRunner or git.git, baseRefOf, fetch, flowMode)))))
	addNode("conflict_route", queued(worktree_life.conflictStage(merge_origin_node.makeConflictRouteNode(baseRef))))
	addNode("conflict_next", queued(worktree_life.conflictNext))
	addNode("merge_complete", queued(worktree_life.mergedHeadStage(worktree_life.mergeCompleteStage(
		merge_origin_node.makeMergeCompleteNode(mergeRunner or git.git)))))
	addNode("mode_check", queued(worktree_life.makeModeNode(flowModeOf)))  # not "flow_mode": a state key of the same name
	addNode("verify_merge", verifyMergeNode(scanVerifyOfState))
	addNode("facts", queued(local_merge_node.makeFactsNode(factsRunner)))
	addNode("local_merge", queued(planGuard(local_merge_node.makeMergeNode(localRunner, flowModeOf),
		"merge_status", local_merge_node.ERROR)))
	addNode("pr_wait", worktree_life.prWaitNode)
	addNode("finish_worktree", leaving(planGuard(finish_worktree_node.makeFinishWorktreeNode(finishRunner, fetch, flowMode,
		recorder=run_cost.recordRun), "finish_status", finish_worktree_node.ERROR)))

	graph.add_edge(START, "create_worktree")
	graph.add_conditional_edges("create_worktree", afterCreate, ["plan_setup", "judge"])
	graph.add_conditional_edges("plan_setup", afterPlan, ["qa_snapshot", "judge"])
	graph.add_edge("qa_snapshot", "qa")
	graph.add_conditional_edges("qa", afterQa, ["qa_guard", "judge"])
	graph.add_conditional_edges("qa_guard", afterQaGuard, ["red_cases", "qa_start", "conflict_next", "judge"])
	graph.add_conditional_edges("red_cases", afterRedCases, ["red_check", "judge"])
	graph.add_conditional_edges("red_check", afterRedCheck, ["qa_start", "count_to_qa", "count_to_qa_only", "judge"])
	graph.add_edge("qa_start", "security_qa")
	graph.add_edge("qa_start", "static_qa")
	graph.add_edge(["security_qa", "static_qa"], "qa_join")
	graph.add_conditional_edges("qa_join", afterFanOut("commit_qa", "count_to_qa", mergeNext="dev_start"),
		["commit_qa", "dev_start", "count_to_qa", "judge"])
	graph.add_conditional_edges("commit_qa", afterQaCommit, ["restore_message", "dev_start", "judge"])
	graph.add_edge("restore_message", "developer_snapshot")
	graph.add_edge("developer_snapshot", "developer")
	graph.add_conditional_edges("developer", afterDeveloper, ["developer_guard", "judge"])
	graph.add_conditional_edges("developer_guard", afterGuard("dev_start"), ["dev_start", "conflict_next", "judge"])
	graph.add_edge("dev_start", "security_dev")
	graph.add_edge("dev_start", "static_dev")
	graph.add_edge("dev_start", "coverage_gate")
	graph.add_edge(["security_dev", "static_dev", "coverage_gate"], "dev_join")
	graph.add_conditional_edges("dev_join", afterFanOut("crap_start", "count_to_developer"),
		["crap_start", "count_to_developer", "judge"])
	graph.add_edge("crap_start", "crap_gate")
	graph.add_edge("crap_start", "mutation_gate")
	graph.add_edge(["crap_gate", "mutation_gate"], "gates_join")
	graph.add_conditional_edges("gates_join", afterGatesJoin,
		["commit_round", "merge_complete", "merge_start", "code_reviewer", "count_to_developer", "judge"])
	graph.add_conditional_edges("commit_round", afterRoundCommit, ["merge_start", "code_reviewer", "judge"])
	graph.add_edge("merge_start", "merge_security")
	graph.add_edge("merge_start", "merge_static")
	graph.add_edge("merge_start", "merge_coverage")
	graph.add_edge(["merge_security", "merge_static", "merge_coverage"], "merge_dev_join")
	graph.add_conditional_edges("merge_dev_join", afterMergeDev, ["merge_crap_start", "count_to_developer", "judge"])
	graph.add_edge("merge_crap_start", "merge_crap")
	graph.add_edge("merge_crap_start", "merge_mutation")
	graph.add_edge(["merge_crap", "merge_mutation"], "merge_gates_join")
	graph.add_conditional_edges("merge_gates_join", afterFanOut("code_reviewer", "count_to_developer"),
		["code_reviewer", "count_to_developer", "judge"])
	graph.add_conditional_edges("code_reviewer", afterReview, ["review_mutant", "judge_route", "review_followups", "judge"])
	graph.add_conditional_edges("judge_route", afterJudgeRoute,
		["count_to_qa", "count_to_qa_only", "count_to_developer", "merge_origin", "needs_decision"])
	graph.add_conditional_edges("review_followups", afterFollowUps,
		["review_mutant", "count_to_qa", "count_to_developer", "needs_decision"])
	graph.add_conditional_edges("review_mutant", afterReviewMutant, ["merge_origin", "judge_route", "judge"])
	graph.add_conditional_edges("merge_origin", afterMergeOrigin, ["merge_start", "mode_check", "conflict_route", "judge"])
	graph.add_conditional_edges("conflict_route", afterConflictRoute, ["conflict_next", "judge"])
	graph.add_conditional_edges("conflict_next", afterConflictNext, ["developer_snapshot", "qa_snapshot", "qa_start"])
	graph.add_conditional_edges("merge_complete", afterMergeComplete, ["merge_start", "judge"])
	graph.add_conditional_edges("mode_check", afterFlowMode, ["verify_merge", "needs_decision"])
	graph.add_conditional_edges("verify_merge", afterVerifyMerge, ["facts", "pr_wait", "judge"])
	graph.add_edge("facts", "local_merge")
	graph.add_conditional_edges("local_merge", afterLocalMerge, ["finish_worktree", "judge", "needs_decision"])
	graph.add_conditional_edges("pr_wait", afterPrWait, ["finish_worktree", "judge"])
	graph.add_conditional_edges("finish_worktree", afterFinish, ["todo_write", "judge"])
	graph.add_conditional_edges("todo_write", afterTodoWrite, [END, "needs_decision"])
	graph.add_conditional_edges("count_to_qa", afterCount("qa_snapshot"), ["qa_snapshot", "judge"])
	graph.add_conditional_edges("count_to_qa_only", afterCount("qa_snapshot"), ["qa_snapshot", "judge"])
	graph.add_conditional_edges("count_to_developer", afterCount("developer_snapshot"), ["developer_snapshot", "judge"])
	graph.add_conditional_edges("judge", afterJudge, JUDGE_ROUTE_TARGETS)
	graph.add_conditional_edges("needs_decision", afterDecision, sorted({target for target, _ in STOP_RETURN.values()}))
	return graph.compile(checkpointer=checkpointer)
