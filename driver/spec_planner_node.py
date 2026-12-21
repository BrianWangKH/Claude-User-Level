"""The spec-planner node kind: an LLM run of the spec planner that writes plans/tests/<topic>.md from the feature plan.

The planner runs as the spec-planner role through roleNode (evidence, the worktree lock, the git pointer check). Its prompt
carries the run, the round and the feature plan path only. Its report (agents/spec-planner.md): STATUS first, then
QUESTIONS (the open questions for the user, or none) and one Q1: line per question. verdictOf reads it:
done (DONE, no question), questions (DONE with open questions; the message holds the Q lines), blocked (BLOCKED: the
spec is too unclear to plan), or error (anything else, a QUESTIONS line that does not match the Q lines included).
An error is never a pass.
"""

from driver import config
from driver.adapter import STATUS_DONE
from driver.agent_report import STATUS_BLOCKED, bodyOf, questionTextOf, statusOf
from driver.nodes import personDecisionOf, roleNode, sessionUpdate

DONE = "done"
QUESTIONS = "questions"
BLOCKED = "blocked"
ERROR = "error"

PLAN_KEY = "plan"  # the state key holding the feature plan path, plans/<topic>.md, relative to the worktree
ANSWERS_KEY = "judge_answers"  # the state key holding the flow-judge's answer lines for the planner's next run


def verdictOf(report):
	"""(outcome, message) of a spec-planner report. message: the Q lines on questions, the body or reason on blocked or
	error, "" on done."""
	status = statusOf(report)
	if status == STATUS_BLOCKED:
		return BLOCKED, bodyOf(report).strip() or "spec-planner report is STATUS: BLOCKED"
	if status is None:
		return ERROR, "spec-planner report has no STATUS"
	if status != STATUS_DONE:
		return ERROR, f"spec-planner report STATUS {status} is not DONE or BLOCKED"
	questions = questionTextOf(report)
	if questions is None:
		return ERROR, "spec-planner report has no valid QUESTIONS line matching its Q lines"
	if questions:
		return QUESTIONS, questions
	return DONE, ""


def buildPrompt(run, round_, plan):
	"""The spec-planner prompt: the run, the round and the feature plan path. Nothing else of the state goes in."""
	template = config.driverValue("driver_spec_planner_prompt_template")
	return template.format(run=run, round=round_, plan=plan)


def specPlannerNode(runner, evidenceDir, budgetUsd):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: spec_planner_outcome (done, questions, blocked or error), report (the header plus BODY), and message
	(the Q lines on questions, the reason on blocked or error, "" on done). A state without a feature plan path is an
	error and the role does not run.
	"""
	def promptOf(state):
		prompt = buildPrompt(state["run"], state.get("failed_rounds", 0), state[PLAN_KEY])
		answers = state.get(ANSWERS_KEY)  # the flow-judge's answers to the planner's open questions (one run takes them)
		if answers:
			prompt = f"{prompt}\n{config.driverValue('driver_judge_answers_text').format(answers=answers)}"
		if state.get("spec_findings"):
			prompt += "\nSpec review findings to address:\n" + state["spec_findings"]
		return personDecisionOf(prompt, state)

	role = roleNode("spec-planner", runner, evidenceDir, budgetUsd, promptOf)

	def node(state):
		plan = state.get(PLAN_KEY)
		if not isinstance(plan, str) or not plan.strip():
			return {"report": {}, "spec_planner_outcome": ERROR,
				"message": f"spec-planner: no feature plan path in the state ({PLAN_KEY})"}
		update = role(state)
		report = update.get("report", {})
		outcome, message = verdictOf(report)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			message = update["message"]
		return {"report": report, "spec_planner_outcome": outcome, "message": message, **sessionUpdate(update)}

	return node
