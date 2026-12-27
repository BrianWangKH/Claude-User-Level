"""The spec-reviewer node kind: an LLM review of a test plan against its feature plan, before any test code is written.

The reviewer runs as the spec-reviewer role through roleNode (evidence, the worktree lock, the git pointer check). Its
prompt carries the run, the round, the test plan path and the feature plan path. Its report (agents/spec-reviewer.md):
STATUS first, then VERDICT (APPROVE or CHANGES REQUESTED), then QUESTIONS (or none), then the numbered findings and one
Q1: line per question. verdictOf reads it:
approved (DONE, APPROVE, no question), questions (DONE with open questions: the judge receives only questions,
while the planner keeps the findings), findings (DONE, CHANGES REQUESTED with findings text; the message is the body), blocked (BLOCKED), or error
(anything else; CHANGES REQUESTED with no findings text included). An error is never a pass.
"""

from driver import config
from driver.adapter import STATUS_DONE
from driver.agent_report import QUESTION_LINE, STATUS_BLOCKED, bodyOf, questionTextOf, statusOf
from driver.nodes import personDecisionOf, roleNode, sessionUpdate

APPROVED = "approved"
QUESTIONS = "questions"
FINDINGS = "findings"
BLOCKED = "blocked"
ERROR = "error"

VERDICT_APPROVE = "APPROVE"  # the spec-reviewer's VERDICT words (agents/spec-reviewer.md)
VERDICT_CHANGES_REQUESTED = "CHANGES REQUESTED"

TEST_PLAN_KEY = "test_plan"  # the state key holding the test plan path, plans/tests/<topic>.md, relative to the worktree
PLAN_KEY = "plan"  # the state key holding the feature plan path, plans/<topic>.md, relative to the worktree


def verdictOf(report, role="spec-reviewer"):
	"""(outcome, message) of a spec-reviewer report. message: the Q lines on questions, the body on findings, the body or
	reason on blocked or error, "" on approved."""
	status = statusOf(report)
	if status == STATUS_BLOCKED:
		return BLOCKED, bodyOf(report).strip() or f"{role} report is STATUS: BLOCKED"
	if status is None:
		return ERROR, f"{role} report has no STATUS"
	if status != STATUS_DONE:
		return ERROR, f"{role} report STATUS {status} is not DONE or BLOCKED"
	verdict = report.get("VERDICT")
	if verdict not in (VERDICT_APPROVE, VERDICT_CHANGES_REQUESTED):
		return ERROR, f"{role} report has no VERDICT APPROVE or CHANGES REQUESTED"
	questions = questionTextOf(report)
	if questions is None:
		return ERROR, f"{role} report has no valid QUESTIONS line matching its Q lines"
	if questions:
		return QUESTIONS, questions
	if verdict == VERDICT_CHANGES_REQUESTED:
		findings = bodyOf(report).strip()
		if not findings:
			return ERROR, f"{role} VERDICT CHANGES REQUESTED with no findings text"
		return FINDINGS, findings
	return APPROVED, ""


def findingsWithoutQuestions(report):
	"""Keep the reviewer's prose across the judge step without reissuing answered questions."""
	return "\n".join(line for line in bodyOf(report).splitlines() if not QUESTION_LINE.match(line.strip())).strip()


def buildPrompt(run, round_, testPlan, plan):
	"""The spec-reviewer prompt: the run, the round, the test plan path and the feature plan path."""
	template = config.driverValue("driver_spec_reviewer_prompt_template")
	return template.format(run=run, round=round_, test_plan=testPlan, plan=plan)


def specReviewerNode(runner, evidenceDir, budgetUsd):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: spec_review_outcome (approved, questions, findings, blocked or error), report (the header plus
	BODY), and message (the Q lines, the findings text, the reason; "" on approved). A state without a test plan path or a
	feature plan path is an error and the role does not run.
	"""
	def promptOf(state):
		return personDecisionOf(buildPrompt(state["run"], state.get("failed_rounds", 0), state[TEST_PLAN_KEY], state[PLAN_KEY]), state)

	role = roleNode("spec-reviewer", runner, evidenceDir, budgetUsd, promptOf)

	def node(state):
		for key in (TEST_PLAN_KEY, PLAN_KEY):
			value = state.get(key)
			if not isinstance(value, str) or not value.strip():
				return {"report": {}, "spec_review_outcome": ERROR,
					"message": f"spec-reviewer: no path in the state ({key})"}
		update = role(state)
		report = update.get("report", {})
		outcome, message = verdictOf(report)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			message = update["message"]
		return {"report": report, "spec_review_outcome": outcome, "message": message, **sessionUpdate(update)}

	return node
