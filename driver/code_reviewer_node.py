"""The code-reviewer node kind: an LLM review of the committed change (HEAD against the base), blind for features.

The reviewer runs as the code-reviewer role through roleNode, the same run machinery the developer uses (evidence, the
worktree lock, the git pointer check). Its prompt carries the run, the round and the diff range. Fix reviews also receive the verified request.
Its report header is read by verdictOf: approved (APPROVE with no developer finding), findings (CHANGES REQUESTED with
developer finding ids), or error (anything else, a missing verdict included). An error is never a pass.

Two more header lines name the findings that are not must-fix: FOLLOW-UP (follow-ups) and NEEDS-DECISION (findings the
reviewer says need a decision). Both are required ("none" when empty), and no finding id may sit on two routes. They are
not routed here: itemsOf lists them, and the minor-fix graph keeps them as pending items in state (followup_items). An
approval judges the pending items (flow_judge_node.followUpNode); a findings review routes its must-fix straight on.

The worktree's plans/ is held outside the worktree while the role runs. A driver killed in that time leaves it there:
the next review puts it back (restoreLeftover) before anything reads the plan. A live review keeps a lock on its hold
directory, so its held copy is never taken; the kernel drops the lock of a dead one.
"""

import fcntl
import hashlib
import os
import re

from driver import config, git, owned_move
from driver.adapter import STATUS_DONE, VERDICT_APPROVE, VERDICT_CHANGES_REQUESTED, parseHeader
from driver.agent_report import textOf
from driver.nodes import holdPathOf, holdRootOf, personDecisionOf, planFingerprintError, roleNode, sessionUpdate

APPROVED = "approved"
FINDINGS = "findings"
ERROR = "error"
NONE = "none"  # the header value of an empty list (FIX-QA, FOLLOW-UP, NEEDS-DECISION)
FOLLOW_UP = "follow-up"  # the kind of an item from the FOLLOW-UP header line
DECISION = "decision"  # the kind of an item from the NEEDS-DECISION header line
FOLLOW_UP_KEY = config.driverValue("driver_follow_up_header_key")
DECISION_KEY = config.driverValue("driver_needs_decision_header_key")

FINDING_ID = re.compile(r"F[0-9]+")  # the ids the reviewer's report uses (agents/code-reviewer.md: F1 F3)


def idsOfHeader(value):
	"""The finding ids of a list header line (FOLLOW-UP, NEEDS-DECISION): [] for none, the ids for a list, None when the line
	is missing, empty or not a list of finding ids."""
	if not isinstance(value, str):
		return None
	tokens = value.split()
	if tokens == [NONE]:
		return []
	if not tokens or not all(FINDING_ID.fullmatch(token) for token in tokens):
		return None
	return tokens


def itemsProblemOf(header, routed):
	"""The reason the FOLLOW-UP or NEEDS-DECISION line is unreadable, or an id sits on two routes; "" when the lines are fine."""
	followUps = idsOfHeader(header.get(FOLLOW_UP_KEY))
	decisions = idsOfHeader(header.get(DECISION_KEY))
	if followUps is None or decisions is None:
		return f"code-reviewer {FOLLOW_UP_KEY} or {DECISION_KEY} line is missing or is not none or a list of finding ids"
	qaText = header.get("FIX-QA", NONE)
	qa = qaText.split() if isinstance(qaText, str) else []
	claimed = [token for token in [*routed, *qa, *followUps, *decisions] if token != NONE]
	if len(set(claimed)) != len(claimed):
		return "code-reviewer finding ids: one finding id is on more than one route"
	return ""


def verdictOf(header):
	"""(outcome, findings, reason) of a code-reviewer report header. Only a clear answer is not an error."""
	if header.get("STATUS") != STATUS_DONE:
		return ERROR, [], "code-reviewer report has no STATUS: DONE"
	routedText = header.get("FIX-DEVELOPER", "")
	if not isinstance(routedText, str):
		return ERROR, [], "code-reviewer FIX-DEVELOPER is not text"
	routed = routedText.split()
	verdict = header.get("VERDICT")
	if verdict == VERDICT_APPROVE:
		if routed not in ([], [NONE]):
			return ERROR, [], "code-reviewer VERDICT APPROVE with developer findings"
		outcome, findings, reason = APPROVED, [], ""
	elif verdict == VERDICT_CHANGES_REQUESTED:
		if not routed or not all(FINDING_ID.fullmatch(token) for token in routed):
			return ERROR, [], "code-reviewer VERDICT CHANGES REQUESTED with no valid developer finding ids"
		outcome, findings, reason = FINDINGS, routed, ""
	else:
		return ERROR, [], "code-reviewer report has no VERDICT"
	problem = itemsProblemOf(header, routed)
	if problem:
		return ERROR, [], problem
	return outcome, findings, reason


def itemsOf(header):
	"""The follow-up and needs-decision items of a reviewer report: [{"id", "kind"}], follow-ups first. Only a report that
	passes verdictOf has items (the caller checks the outcome first)."""
	followUps = idsOfHeader(header.get(FOLLOW_UP_KEY)) or []
	decisions = idsOfHeader(header.get(DECISION_KEY)) or []
	return [{"id": token, "kind": FOLLOW_UP} for token in followUps] + [{"id": token, "kind": DECISION} for token in decisions]


def reviewFromText(text):
	"""The verdict of a reviewer's final text: its header lines. Garbled or empty text is an error."""
	return verdictOf(parseHeader(text))


def buildPrompt(base, run, round_):
	"""The reviewer's prompt: the run, the round and the diff range. Nothing else of the state goes in (never the plan)."""
	template = config.driverValue("driver_code_reviewer_prompt_template")
	return template.format(run=run, round=round_, range=f"{base}..HEAD",
		mutants_field=config.driverValue("driver_mutants_field"), mutants_max=config.driverValue("driver_mutants_max_count"))


class HoldError(Exception):
	"""The worktree's plans directory could not be held or restored: the code reviewer does not run (or its result is an error)."""


def plansPathOf(cwd):
	"""The worktree's plans directory (driver_create_worktree_plan_dir)."""
	return os.path.join(cwd, config.driverValue("driver_create_worktree_plan_dir"))


def lockHold(cwd, root):
	"""The descriptor that holds cwd's hold directory for this process, or None when there is nothing to hold or restore.
	Raises HoldError when a live review has it. The caller closes it; a process that dies loses it."""
	held = holdPathOf(cwd, root)
	if not os.path.lexists(os.path.dirname(held)) and not os.path.lexists(plansPathOf(cwd)):
		return None
	try:
		os.makedirs(os.path.dirname(held), exist_ok=True)
		descriptor = os.open(os.path.dirname(held), os.O_RDONLY | os.O_DIRECTORY)
	except OSError as error:
		raise HoldError(f"cannot hold {plansPathOf(cwd)} at {held}: {error}") from error
	try:
		fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
	except OSError as error:
		os.close(descriptor)
		raise HoldError(f"a code review of {cwd} is in progress and holds its plans at {held}: {error}") from error
	return descriptor


def restoreLeftover(cwd, root):
	"""Puts back the held copy a dead review left. The caller has the hold lock. A plans that exists again is never
	overwritten: that raises HoldError. Temporary data is removed only when a record proves it ours (owned_move.py)."""
	plans, held = plansPathOf(cwd), holdPathOf(cwd, root)
	try:
		owned_move.settle(plans, held, os.path.dirname(held))
		if not os.path.lexists(held):
			return
		if os.path.lexists(plans):
			raise HoldError(f"{plans} exists, and an interrupted code review holds another copy at {held}: nothing was "
				f"overwritten. Keep the right one at {plans}, move {held} away, then continue the run")
		owned_move.move(held, plans, os.path.dirname(held))
	except OSError as error:
		raise HoldError(f"cannot restore {held} to {plans}: {error}") from error


def restorePlans(plans, held):
	"""Moves the held copy back to plans. Never overwrites: a plans that exists is refused and the held copy stays."""
	if os.path.lexists(plans):
		raise HoldError(f"{plans} exists, so the held copy {held} is not restored")
	try:
		owned_move.move(held, plans, os.path.dirname(held))
	except OSError as error:
		raise HoldError(f"cannot restore {held} to {plans}: {error}") from error


def holdPlans(cwd, root):
	"""Moves cwd's plans directory to its held copy before the role runs. True when one was moved (restorePlans puts it
	back), False when there is none. The caller has the hold lock and has restored any leftover. Raises HoldError when the
	move fails."""
	plans, held = plansPathOf(cwd), holdPathOf(cwd, root)
	if not os.path.lexists(plans):
		return False
	try:
		owned_move.move(plans, held, os.path.dirname(held))
	except OSError as error:
		raise HoldError(f"cannot hold {plans} at {held}: {error}") from error
	return True


def recoverPlans(cwd, root):
	"""restoreLeftover under the hold lock, for a caller that reads the plan before the review node runs."""
	descriptor = lockHold(cwd, root)
	if descriptor is None:
		return
	try:
		restoreLeftover(cwd, root)
	finally:
		os.close(descriptor)


def withHoldLock(node, root):
	"""node, holding the hold lock for the whole review: a copy a dead run left is put back first, before node reads the plan."""
	def run(state):
		cwd = state["cwd"]
		try:
			descriptor = lockHold(cwd, root)
		except HoldError as error:
			return errorUpdate(str(error))
		try:
			restoreLeftover(cwd, root)
		except HoldError as error:
			return errorUpdate(str(error))
		else:
			return node(state)
		finally:
			if descriptor is not None:
				os.close(descriptor)

	return run


def errorUpdate(message):
	"""The state update of a code-reviewer node that failed before or after its role: an error, never a pass."""
	return {"report": {}, "review_outcome": ERROR, "findings": [], "message": message, "review_head": None,
		"review_mutants": [], "review_green_mutants": []}


def headOf(cwd, gitRunner):
	"""The commit HEAD names in cwd, or None when git cannot tell (fail closed)."""
	try:
		return gitRunner(cwd, "rev-parse", "HEAD").strip() or None
	except git.GitError:
		return None


def resultsClauseOf(state):
	"""The mutation results of the change (every judged mutant, caught and survived, from the mutation gate's mutation_results)
	and the CRAP findings the gate recorded (crap_report), for the reviewer to judge. Always text: the none text when the gate ran
	no mutant."""
	items = state.get("mutation_results") or []
	lines = [config.driverValue("driver_mutant_result_line").format(outcome=item.get("outcome", ""), file=item.get("file", ""),
		line=item.get("line", ""), kind=item.get("kind", "")) for item in items]
	parts = [config.driverValue("driver_mutant_results_heading") + "\n" + "\n".join(lines) if lines
		else config.driverValue("driver_mutant_results_none_text")]
	crap = state.get("crap_report") or ""
	if crap:
		parts.append(config.driverValue("driver_crap_report_heading") + "\n" + crap)
	return "\n".join(parts)


def greenClauseOf(cases, base):
	"""The prompt's part on the green cases (green_proof.py), after everything that is asked anyway; "" when there are none."""
	if not cases:
		return ""
	return "\n" + config.driverValue("driver_green_cases_prompt_text").format(cases="\n".join(f"- {case}" for case in cases), base=base,
		field=config.driverValue("driver_green_mutants_field"), mutants_field=config.driverValue("driver_mutants_field"))


def mutantsOf(report, outcome):
	"""The state keys of the report's two mutants fields, each on its own; both [] on an error."""
	return {key: report.get(config.driverValue(field), []) if outcome != ERROR else []
		for key, field in (("review_mutants", "driver_mutants_field"), ("review_green_mutants", "driver_green_mutants_field"))}


def specClauseOf(spec):
	"""The prompt clause that names the inferred-spec file (feature flow only); "" when the node has no spec file."""
	if not spec:
		return ""
	return " " + config.driverValue("driver_code_reviewer_spec_clause").format(spec=spec)


def withFixRequest(review, holdRoot=None):
	"""Read exactly the fingerprinted bytes, after a dead review's held copy is put back. Hold the plan directory as usual."""
	def run(state):
		try:
			recoverPlans(state["cwd"], holdRootOf(holdRoot))
			with open(state["protected_plan"], "rb") as handle:
				request = handle.read()
			if hashlib.sha256(request).hexdigest() != state["plan_fingerprint"]:
				return errorUpdate("fix review request differs from the protected plan")
			state = {**state, "fix_request": request.decode("utf-8")}
		except (KeyError, OSError, UnicodeError) as error:
			return errorUpdate(f"cannot read the fix request: {error}")
		except HoldError as error:
			return errorUpdate(str(error))
		return review(state)
	return run


def reviewerPrompt(baseRef, specPath):
	def promptOf(state):
		spec = specPath(state) if specPath else None
		base = git.baseCommit(state["cwd"], baseRef)
		prompt = buildPrompt(base, state["run"], state.get("failed_rounds", 0))
		if not spec and "fix_request" in state:
			prompt += "\nFix review. Check this original request against the change:\n" + state["fix_request"]
		return personDecisionOf(prompt + specClauseOf(spec) + "\n" + resultsClauseOf(state)
			+ greenClauseOf(state.get("green_cases"), base), state)

	return promptOf


def codeReviewerNode(runner, evidenceDir, budgetUsd, baseRef=None, gitRunner=git.git, holdRoot=None, specPath=None):
	"""runner: a RoleRunner (or any object with runRole). budgetUsd: the --max-budget-usd of this role process (injected).
	baseRef: the branch the topic was cut from (default: the worktree's recorded target). gitRunner(cwd, *args) runs git (default git.git).
	holdRoot: the directory plans/ is held in while the role runs (default: driver_code_reviewer_plans_hold_root).
	The worktree's plans/ is moved there before the role and moved back after it, whether the role returns or raises.
	specPath(state) -> the file the reviewer writes its inferred spec to (feature flow; None for the minor-fix graph). The
	file is removed before the role runs, so only this round's file counts: an approval without it is an error, and an
	approval with it puts its path in the state as inferred_spec (the verifier reads it).

	The state update: review_outcome (approved, findings or error), findings (the developer finding ids; [] unless
	findings), report (the header), message (the developer's message on findings; the reason on error; "" on approved),
	and review_head: HEAD read before the role runs when the outcome is approved, else None. review_mutants, and for the state's
	green_cases review_green_mutants: the reviewer's optional mutants (schema-checked by the adapter); [] when none or on an error.
	On a clear verdict (approved or findings): review_count (this review's number in the run) and followup_items, one pending
	entry per FOLLOW-UP or NEEDS-DECISION id (key "<review>:<id>", decision "", body = the report text).
	"""
	role = roleNode("code-reviewer", runner, evidenceDir, budgetUsd, reviewerPrompt(baseRef, specPath))

	root = holdRootOf(holdRoot)

	def node(state):
		cwd = state["cwd"]
		head = headOf(cwd, gitRunner)
		spec = specPath(state) if specPath else None
		planError = planFingerprintError(state)
		if planError:
			return errorUpdate(planError)
		try:
			held = holdPlans(cwd, root)
		except HoldError as error:
			return errorUpdate(str(error))
		roleState = state
		if held and state.get("protected_plan"):
			relative = os.path.relpath(state["protected_plan"], plansPathOf(cwd))
			roleState = {**state, "protected_plan": os.path.join(holdPathOf(cwd, root), relative)}
		if spec and os.path.lexists(spec):
			os.remove(spec)  # an earlier round's spec must not pass for this round's
		try:
			update = role(roleState)
		except BaseException:
			if held:  # the role's own exception propagates; a failed restore is kept by the held copy for the next run
				restorePlans(plansPathOf(cwd), holdPathOf(cwd, root))
			raise
		if held:
			try:
				restorePlans(plansPathOf(cwd), holdPathOf(cwd, root))
			except HoldError as error:
				return errorUpdate(str(error))
		planError = planFingerprintError(state)
		if planError:
			return errorUpdate(planError)
		report = update.get("report", {})
		outcome, findings, reason = verdictOf(report)
		if spec and outcome == APPROVED and not os.path.isfile(spec):
			outcome, reason = ERROR, f"code-reviewer approved but wrote no inferred spec at {spec}"
		specUpdate = {"inferred_spec": spec} if spec and outcome == APPROVED else {}
		mutants = mutantsOf(report, outcome)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			reason = update["message"]
		if outcome == FINDINGS:
			message = f"code-reviewer VERDICT {VERDICT_CHANGES_REQUESTED}; FIX-DEVELOPER {' '.join(findings)}"
		elif outcome == APPROVED:
			message = ""  # an approval clears the message of an earlier failure
		else:
			message = reason
		reviewHead = head if outcome in (APPROVED, FINDINGS) else None  # a findings review's head: the flow judge may overrule it
		if outcome == ERROR:
			return {"report": report, "review_outcome": outcome, "findings": findings, "message": message,
				"review_head": reviewHead, **mutants, **sessionUpdate(update)}
		count = state.get("review_count", 0) + 1
		entries = [{"key": f"{count}:{item['id']}", "review": count, "id": item["id"], "kind": item["kind"],
			"body": textOf(report), "decision": "", "text": "", "date": ""} for item in itemsOf(report)]
		return {"report": report, "review_outcome": outcome, "findings": findings, "message": message,
			"review_head": reviewHead, **mutants, "review_count": count, "followup_items": entries,
			**specUpdate, **sessionUpdate(update)}

	return withHoldLock(node, root)
