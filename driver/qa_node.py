"""The qa node kind: an LLM run of the QA role that turns a reviewed test plan into automated tests.

The QA role writes tests only (regression tests for small fixes, tests for the gaps a code reviewer reports); it never writes
implementation. The node runs the role through roleNode, the same run machinery as the developer and the code reviewer
(evidence, the worktree lock, the git pointer check). Its prompt carries the run, the round, the test plan path and the review
findings text (the state's message), never the implementation request. Its report header is read by qaVerdictOf: done
(STATUS: DONE), blocked (STATUS: BLOCKED, the agent needs input), or error (any other STATUS, a missing header included).
An error is never a pass.
"""

from driver import config, project_test_command
from driver.adapter import STATUS_DONE, parseHeader
from driver.nodes import personDecisionOf, roleNode, sessionUpdate

DONE = "done"
BLOCKED = "blocked"
ERROR = "error"

STATUS_BLOCKED = "BLOCKED"  # the qa report's blocked status (agents/qa.md, agent-common Report)

TEST_PLAN_KEY = "test_plan"  # the state key holding the test plan path, plans/tests/<topic>.md, relative to the worktree
FINDINGS_KEY = "message"  # the review findings text: the state key the developer's prompt reads too (minor_fix.promptOf)
NO_FINDINGS = "none"


def qaVerdictOf(header):
	"""(outcome, reason) of a qa report header. Only STATUS: DONE is a result; BLOCKED needs input; anything else is an error."""
	status = header.get("STATUS")
	if status == STATUS_DONE:
		return DONE, ""
	if status == STATUS_BLOCKED:
		return BLOCKED, "qa report is STATUS: BLOCKED"
	if status is None:
		return ERROR, "qa report has no STATUS"
	return ERROR, f"qa report STATUS {status} is not DONE or BLOCKED"


def reportFromText(text):
	"""The outcome of a qa agent's final text: its header lines. Garbled or empty text is an error."""
	return qaVerdictOf(parseHeader(text))


def buildPrompt(run, round_, testPlan, findings, testCommand):
	"""The qa prompt: the run, the round, the test plan path, the review findings text (none when there are none) and the
	project test command line (project_test_command.testCommandLine). No implementation request goes in."""
	template = config.driverValue("driver_qa_prompt_template")
	return template.format(run=run, round=round_, test_plan=testPlan, findings=findings or NO_FINDINGS,
		test_command=testCommand)


def qaNode(runner, evidenceDir, budgetUsd):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: qa_outcome (done, blocked or error), report (the header), and message (the reason on blocked or error;
	"" on done). A state without a test plan path is an error and the role does not run.
	"""
	def promptOf(state):
		return personDecisionOf(buildPrompt(state["run"], state.get("failed_rounds", 0), state[TEST_PLAN_KEY],
			state.get(FINDINGS_KEY, ""), project_test_command.testCommandLine(state["cwd"])), state)

	role = roleNode("qa", runner, evidenceDir, budgetUsd, promptOf)

	def node(state):
		testPlan = state.get(TEST_PLAN_KEY)
		if not isinstance(testPlan, str) or not testPlan.strip():
			return {"report": {}, "qa_outcome": ERROR, "message": f"qa: no test plan path in the state ({TEST_PLAN_KEY})"}
		update = role(state)
		report = update.get("report", {})
		outcome, reason = qaVerdictOf(report)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			reason = update["message"]
		message = "" if outcome == DONE else reason
		return {"report": report, "qa_outcome": outcome, "message": message, **sessionUpdate(update)}

	return node
