"""The code-reviewer node kind: an LLM review of the committed change (HEAD against the base), blind for features.

The reviewer runs as the code-reviewer role through roleNode, the same run machinery the developer uses (evidence, the
worktree lock, the git pointer check). Its prompt carries the run, the round and the diff range. Fix reviews also receive the verified request.
Its report header is read by verdictOf: approved (APPROVE with no developer finding), findings (CHANGES REQUESTED with
developer finding ids), or error (anything else, a missing verdict included). An error is never a pass.

Two more header lines name the findings that are not must-fix: FOLLOW-UP (follow-ups) and NEEDS-DECISION (findings the
reviewer says need a decision). Both are required ("none" when empty), and no finding id may sit on two routes. They are
not routed here: itemsOf lists them, and the minor-fix graph keeps them as pending items in state (followup_items). An
approval judges the pending items (flow_judge_node.followUpNode); a findings review routes its must-fix straight on.
"""

import hashlib
import os
import re
import shutil

from driver import config, git
from driver.adapter import STATUS_DONE, VERDICT_APPROVE, VERDICT_CHANGES_REQUESTED, parseHeader
from driver.agent_report import textOf
from driver.nodes import personDecisionOf, planFingerprintError, roleNode, sessionUpdate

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


def holdPathOf(cwd, root):
	"""The held copy of cwd's plans directory: <root>/<sha256 of the worktree's resolved path>/<plans name>. Keyed by the
	path, not the name, so two worktrees never share a held copy."""
	digest = hashlib.sha256(os.path.realpath(cwd).encode("utf-8")).hexdigest()
	return os.path.join(root, digest, config.driverValue("driver_create_worktree_plan_dir"))


def restorePlans(plans, held):
	"""Moves the held copy back to plans. Never overwrites: a plans that exists is refused and the held copy stays."""
	if os.path.lexists(plans):
		raise HoldError(f"{plans} exists, so the held copy {held} is not restored")
	try:
		shutil.move(held, plans)  # not os.rename: the hold root can be on another filesystem
	except OSError as error:
		raise HoldError(f"cannot restore {held} to {plans}: {error}") from error


def holdPlans(cwd, root):
	"""Moves cwd's plans directory to its held copy before the role runs. True when one was moved (restorePlans puts it
	back), False when there is none. A held copy left by a run that died is restored first. Raises HoldError, with nothing
	moved by this call, when plans and a held copy both exist or a move fails."""
	plans = plansPathOf(cwd)
	held = holdPathOf(cwd, root)
	if os.path.lexists(held):
		if os.path.lexists(plans):
			raise HoldError(f"both {plans} and the held copy {held} exist: the code reviewer does not run")
		restorePlans(plans, held)
	if not os.path.lexists(plans):
		return False
	try:
		os.makedirs(os.path.dirname(held), exist_ok=True)
		shutil.move(plans, held)
	except OSError as error:
		raise HoldError(f"cannot hold {plans} at {held}: {error}") from error
	return True


def errorUpdate(message):
	"""The state update of a code-reviewer node that failed before or after its role: an error, never a pass."""
	return {"report": {}, "review_outcome": ERROR, "findings": [], "message": message, "review_head": None,
		"review_mutants": []}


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


def specClauseOf(spec):
	"""The prompt clause that names the inferred-spec file (feature flow only); "" when the node has no spec file."""
	if not spec:
		return ""
	return " " + config.driverValue("driver_code_reviewer_spec_clause").format(spec=spec)


def withFixRequest(review):
	"""Read exactly the fingerprinted bytes. Hold the plan directory as usual."""
	def run(state):
		try:
			with open(state["protected_plan"], "rb") as handle:
				request = handle.read()
			if hashlib.sha256(request).hexdigest() != state["plan_fingerprint"]:
				return errorUpdate("fix review request differs from the protected plan")
			state = {**state, "fix_request": request.decode("utf-8")}
		except (KeyError, OSError, UnicodeError) as error:
			return errorUpdate(f"cannot read the fix request: {error}")
		return review(state)
	return run


def reviewerPrompt(baseRef, specPath):
	def promptOf(state):
		spec = specPath(state) if specPath else None
		prompt = buildPrompt(git.baseCommit(state["cwd"], baseRef), state["run"], state.get("failed_rounds", 0))
		if not spec and "fix_request" in state:
			prompt += "\nFix review. Check this original request against the change:\n" + state["fix_request"]
		return personDecisionOf(prompt + specClauseOf(spec) + "\n" + resultsClauseOf(state), state)

	return promptOf


def codeReviewerNode(runner, evidenceDir, budgetUsd, baseRef=None, gitRunner=git.git, holdRoot=None, specPath=None):
	"""runner: a RoleRunner (or any object with runRole). budgetUsd: the --max-budget-usd of this role process (injected).
	baseRef: the branch the topic was cut from (default: home.json). gitRunner(cwd, *args) runs git (default git.git).
	holdRoot: the directory plans/ is held in while the role runs (default: driver_code_reviewer_plans_hold_root).
	The worktree's plans/ is moved there before the role and moved back after it, whether the role returns or raises.
	specPath(state) -> the file the reviewer writes its inferred spec to (feature flow; None for the minor-fix graph). The
	file is removed before the role runs, so only this round's file counts: an approval without it is an error, and an
	approval with it puts its path in the state as inferred_spec (the verifier reads it).

	The state update: review_outcome (approved, findings or error), findings (the developer finding ids; [] unless
	findings), report (the header), message (the developer's message on findings; the reason on error; "" on approved),
	and review_head: HEAD read before the role runs when the outcome is approved, else None. review_mutants: the reviewer's
	optional mutants (driver_mutants_field, schema-checked by the adapter); [] when none or on an error.
	On a clear verdict (approved or findings): review_count (this review's number in the run) and followup_items, one pending
	entry per FOLLOW-UP or NEEDS-DECISION id (key "<review>:<id>", decision "", body = the report text).
	"""
	role = roleNode("code-reviewer", runner, evidenceDir, budgetUsd, reviewerPrompt(baseRef, specPath))

	root = os.path.expanduser(holdRoot or config.driverValue("driver_code_reviewer_plans_hold_root"))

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
		mutants = report.get(config.driverValue("driver_mutants_field"), []) if outcome != ERROR else []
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
				"review_head": reviewHead, "review_mutants": mutants, **sessionUpdate(update)}
		count = state.get("review_count", 0) + 1
		entries = [{"key": f"{count}:{item['id']}", "review": count, "id": item["id"], "kind": item["kind"],
			"body": textOf(report), "decision": "", "text": "", "date": ""} for item in itemsOf(report)]
		return {"report": report, "review_outcome": outcome, "findings": findings, "message": message,
			"review_head": reviewHead, "review_mutants": mutants, "review_count": count, "followup_items": entries,
			**specUpdate, **sessionUpdate(update)}

	return node
