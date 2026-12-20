"""The verifier node kind: the real-data judge of a finished branch against its approved plan (agents/verifier.md).

The verifier runs as the verifier role through roleNode (evidence, the worktree lock, the git pointer check). Its prompt
carries the run, the approved plan path and the branch. Its report (agents/verifier.md): STATUS
first (DONE, or BLOCKED with the reason), then VERDICT (pass or fail), then one check line per rule or judge item,
'V<n> ok: <rule> - <evidence>' or 'V<n> fail: <rule> - <evidence>'. verdictOf reads it:
pass (DONE, VERDICT pass, every check ok), fail (DONE, VERDICT fail, the fail check lines go back as the message),
blocked (BLOCKED: the check could not be judged for a cause outside the branch), or error (anything else; a VERDICT that
disagrees with the check lines included). An error is never a pass.
"""

import re

from driver import config
from driver.adapter import STATUS_DONE
from driver.agent_report import STATUS_BLOCKED, bodyOf, statusOf
from driver.nodes import personDecisionOf, roleNode, sessionUpdate

PASS = "pass"
FAIL = "fail"
BLOCKED = "blocked"
ERROR = "error"

PLAN_KEY = "plan"  # the state key holding the approved plan path (the copy the verifier reads, plan.md)
BRANCH_KEY = "branch"  # the state key holding the branch judged
SPEC_KEY = "inferred_spec"  # the state key holding the spec the code reviewer inferred from the code (its approval wrote it)

TODO_DECISION = "todo"  # the followup item decision the verifier judges (a review TODO of this run)

CHECK_LINE = re.compile(r"^(V[0-9]+) (ok|fail): (.*)$")


def checkLinesOf(body):
	"""[(status, line text)] for each V line of the body, in order; status is ok or fail."""
	found = []
	for line in body.splitlines():
		match = CHECK_LINE.match(line.strip())
		if match:
			found.append((match.group(2), line.strip()))
	return found


def verdictOf(report):
	"""(outcome, message) of a verifier report. message: the fail check lines on fail, the body or reason on blocked or
	error, "" on pass."""
	status = statusOf(report)
	if status == STATUS_BLOCKED:
		return BLOCKED, bodyOf(report).strip() or "verifier report is STATUS: BLOCKED"
	if status is None:
		return ERROR, "verifier report has no STATUS"
	if status != STATUS_DONE:
		return ERROR, f"verifier report STATUS {status} is not DONE or BLOCKED"
	verdict = report.get("VERDICT")
	if verdict not in (PASS, FAIL):
		return ERROR, "verifier report has no VERDICT pass or fail"
	checks = checkLinesOf(bodyOf(report))
	if not checks:
		return ERROR, "verifier report has no V check line"
	failed = [text for result, text in checks if result == FAIL]
	if verdict == PASS and failed:
		return ERROR, "verifier VERDICT pass with a failing V check"
	if verdict == FAIL and not failed:
		return ERROR, "verifier VERDICT fail with no failing V check"
	if verdict == PASS:
		return PASS, ""
	return FAIL, "\n".join(failed)


def todosOf(items):
	"""The review TODO texts of the run's followup items (decision todo), one per line; the none text when there are none."""
	texts = [item.get("text", "") for item in items or () if item.get("decision") == TODO_DECISION and item.get("text")]
	if not texts:
		return config.driverValue("driver_verifier_todos_none_text")
	return "\n".join(f"- {text}" for text in texts)


def buildPrompt(run, plan, branch, spec, todos):
	"""The verifier prompt: the run, the approved plan path, the inferred spec path, the branch and the review TODO lines
	(todosOf). Nothing else of the state goes in."""
	template = config.driverValue("driver_verifier_prompt_template")
	return template.format(run=run, plan=plan, branch=branch, spec=spec, todos=todos)


def verifierNode(runner, evidenceDir, budgetUsd):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: verifier_outcome (pass, fail, blocked or error), report (the header plus BODY), and message (the fail
	check lines on fail, the reason on blocked or error, "" on pass). A state without an approved plan path or a branch
	is an error and the role does not run. The key is verifier_outcome, never verify_outcome: that key is the real-data
	check script's result (merge_checks checkRealData).
	"""
	def promptOf(state):
		return personDecisionOf(buildPrompt(state["run"], state[PLAN_KEY], state[BRANCH_KEY], state[SPEC_KEY], todosOf(state.get("followup_items"))), state)

	role = roleNode("verifier", runner, evidenceDir, budgetUsd, promptOf)

	def node(state):
		for key in (PLAN_KEY, BRANCH_KEY, SPEC_KEY):
			value = state.get(key)
			if not isinstance(value, str) or not value.strip():
				return {"report": {}, "verifier_outcome": ERROR, "message": f"verifier: no value in the state ({key})"}
		update = role(state)
		report = update.get("report", {})
		outcome, message = verdictOf(report)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			message = update["message"]
		return {"report": report, "verifier_outcome": outcome, "message": message, **sessionUpdate(update)}

	return node
