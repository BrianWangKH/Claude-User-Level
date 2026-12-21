"""The report parts shared by the agents whose report has lines after its header: spec-planner, spec-reviewer,
flow-judge, investigator and verifier.

A report is read in two parts. The header (KEY: value lines, adapter.parseHeader) carries STATUS, QUESTIONS and VERDICT.
The body (the whole result text, kept under adapter.BODY_KEY for the roles in driver_report_body_roles) carries the
lines a parser needs after the header: Q1: lines, numbered findings, DECISION lines, F lines and V lines. Every helper
here returns None, [] or "" for a part it cannot read; the role's verdict function turns that into an error, never a pass.
"""

import re

from driver.adapter import BODY_KEY, HEADER_LINE, parseHeader

STATUS_DONE = "DONE"
STATUS_BLOCKED = "BLOCKED"

NO_QUESTIONS = "none"  # the QUESTIONS value of a report with no open question (agents/spec-planner.md, spec-reviewer.md)
QUESTION_ID = re.compile(r"Q[0-9]+")
QUESTION_LINE = re.compile(r"^(Q[0-9]+):\s*(.+)$")


def parseReport(text):
	"""The report of a role's final text: its header, plus the whole text under BODY_KEY."""
	header = parseHeader(text)
	header[BODY_KEY] = text
	return header


def statusOf(report):
	"""The STATUS value, or None when the header has none."""
	status = report.get("STATUS")
	return status if isinstance(status, str) else None


def textOf(report):
	"""The whole result text of a report, "" when it has none (a role outside driver_report_body_roles, or a failed run)."""
	text = report.get(BODY_KEY, "")
	return text if isinstance(text, str) else ""


def bodyOf(report):
	"""The body of a report: the text after its header block (the same header lines parseHeader reads, after any leading
	blank lines). Use textOf for a parser whose lines can look like header lines (flow-judge's DECISION lines)."""
	lines = textOf(report).splitlines()
	index = 0
	while index < len(lines) and not lines[index].strip():
		index += 1
	while index < len(lines) and HEADER_LINE.match(lines[index]):
		index += 1
	return "\n".join(lines[index:])


def questionsOf(report):
	"""The question ids of the QUESTIONS header line: [] for none, ["Q1", "Q2"] for a list; None when the line is missing
	or is neither none nor a list of Qn ids."""
	text = report.get("QUESTIONS")
	if not isinstance(text, str):
		return None
	if text == NO_QUESTIONS:
		return []
	ids = text.split()
	if not ids or not all(QUESTION_ID.fullmatch(token) for token in ids):
		return None
	return ids


def questionLinesOf(body):
	"""{Qn: text} for each Qn: line of the body (a repeated id keeps its last line)."""
	found = {}
	for line in body.splitlines():
		match = QUESTION_LINE.match(line.strip())
		if match:
			found[match.group(1)] = match.group(2).strip()
	return found


def questionTextOf(report):
	"""The open questions of a report as text, one Qn: line each, in QUESTIONS order; None when the QUESTIONS line and the
	Q lines of the body do not name the same ids (a question with no text, or text with no question, is never guessed)."""
	ids = questionsOf(report)
	if ids is None:
		return None
	lines = questionLinesOf(bodyOf(report))
	if set(lines) != set(ids):
		return None
	return "\n".join(f"{qid}: {lines[qid]}" for qid in ids)
