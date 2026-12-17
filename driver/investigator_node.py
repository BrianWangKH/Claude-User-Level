"""The investigator node kind: a read-only LLM answer to one question about the code or the docs (agents/investigator.md).

The investigator runs as the investigator role through roleNode (evidence, the worktree lock, the git pointer check). Its
prompt carries the run and the one question (the state's question) only. Its report (agents/investigator.md): STATUS
first (DONE or BLOCKED), then ANSWER, then one F line per conclusion as 'F1: <conclusion> - <path:line>[, <path:line>]'
(a source may end with '(inferred)'), then Unclear and Not read. verdictOf reads it:
done (DONE, a non-empty ANSWER, and at least one F line whose every source is a path:line citation), blocked (BLOCKED:
the answer is partial, the rest is in Not read), or error (anything else, an F line with no source included). The whole
report, F lines included, is in the state key report. An error is never a pass.
"""

import re

from driver import config
from driver.adapter import STATUS_DONE
from driver.agent_report import STATUS_BLOCKED, bodyOf, statusOf
from driver.nodes import roleNode

DONE = "done"
BLOCKED = "blocked"
ERROR = "error"

QUESTION_KEY = "question"  # the state key holding the one question to answer
FINDING_LINE = re.compile(r"^F([0-9]+):\s*(.*)$")
SOURCE = re.compile(r"\S+:[0-9]+(?:-[0-9]+)?(?: \(inferred\))?")  # path:line or path:start-end, optionally (inferred)


def findingsOf(body):
	"""The F line texts of the body, in order (the text after 'F<n>: ')."""
	found = []
	for line in body.splitlines():
		match = FINDING_LINE.match(line.strip())
		if match:
			found.append(match.group(2).strip())
	return found


def sourcedFinding(text):
	"""True when an F line text is 'conclusion - sources' and every comma-separated source is a path:line citation."""
	_, separator, sources = text.rpartition(" - ")
	if not separator or not sources.strip():
		return False
	return all(SOURCE.fullmatch(part.strip()) for part in sources.split(","))


def verdictOf(report):
	"""(outcome, message) of an investigator report. message: the reason on blocked or error, "" on done."""
	status = statusOf(report)
	if status == STATUS_BLOCKED:
		return BLOCKED, bodyOf(report).strip() or "investigator report is STATUS: BLOCKED"
	if status is None:
		return ERROR, "investigator report has no STATUS"
	if status != STATUS_DONE:
		return ERROR, f"investigator report STATUS {status} is not DONE or BLOCKED"
	answer = report.get("ANSWER")
	if not isinstance(answer, str) or not answer.strip():
		return ERROR, "investigator report has no ANSWER"
	findings = findingsOf(bodyOf(report))
	if not findings:
		return ERROR, "investigator report has no F line"
	for finding in findings:
		if not sourcedFinding(finding):
			return ERROR, f"investigator F line has no path:line source: {finding}"
	return DONE, ""


def buildPrompt(run, question):
	"""The investigator prompt: the run and the one question. Nothing else of the state goes in."""
	template = config.driverValue("driver_investigator_prompt_template")
	return template.format(run=run, question=question)


def investigatorNode(runner, evidenceDir, budgetUsd):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: investigator_outcome (done, blocked or error), report (the header plus BODY), and message (the reason
	on blocked or error; "" on done). A state without a question is an error and the role does not run.
	"""
	def promptOf(state):
		return buildPrompt(state["run"], state[QUESTION_KEY])

	role = roleNode("investigator", runner, evidenceDir, budgetUsd, promptOf)

	def node(state):
		question = state.get(QUESTION_KEY)
		if not isinstance(question, str) or not question.strip():
			return {"report": {}, "investigator_outcome": ERROR,
				"message": f"investigator: no question in the state ({QUESTION_KEY})"}
		update = role(state)
		report = update.get("report", {})
		outcome, message = verdictOf(report)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			message = update["message"]
		return {"report": report, "investigator_outcome": outcome, "message": message}

	return node
