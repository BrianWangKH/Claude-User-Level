"""The flow-judge node kind: an LLM decision the flow cannot make mechanically (agents/flow-judge.md).

The judge runs as the flow-judge role through roleNode (evidence, the worktree lock, the git pointer check). Its prompt
carries the run, the round, the decision kind, the feature plan path and the material (the state's message: the reports
or questions, verbatim). Its report has no STATUS line: its answer is the DECISION lines of the body, one decision per
line, plus optional why: lines. Each kind has its own line grammar (GRAMMAR below):

questions: answer Qn <decision> | ask-user Qn <question>
blocked:   must-fix qa|developer <what to do> | ask-user <question>
approve:   none (alone) | must-fix qa|developer <what to do> | todo <what to record>
route:     none (alone: nothing to fix) | must-fix qa|developer <finding id and what to do> | todo <what to record>
blocked:   must-fix qa|developer <what to do> | ask-user <question> | todo <what to record>
followup:  todo I<n> <item to record> | must-fix qa|developer I<n> <what to do> | ask-user I<n> <question>
           (one answer per item label I<n>, see followUpNode)

A todo line is recorded whatever the verdict (approve, route, blocked): flowJudgeNode puts it in followup_items as a decided
todo, so the run's todo record gets it. A todo is not a fix, and a verdict that holds only todo lines proceeds (todo-only).

verdictOf reads the DECISION lines: ask-user (any ask-user line: the user decides), must-fix (any must-fix line, no
ask-user), todo-only (todo lines and nothing else actionable: the run proceeds), clear (none), or error (no DECISION line,
a line outside the kind's grammar, none beside other lines). The message holds the non-clear actionable DECISION lines
verbatim. An error is never a pass.

followUpNode: the follow-up decision of an approved review. It judges every pending item of the run (followup_items with
no decision yet) in one flow-judge call, with its own call bound (followup_judge_calls), and answers each item: a todo is
recorded (the run goes on), a must-fix goes back to its role, an ask-user (or no single answer, a repeat, an error, or the
bound) is the person's.
"""

import datetime
import hashlib
import re

from driver import config
from driver.agent_report import textOf
from driver.nodes import personDecisionOf, roleNode, sessionUpdate

ASK_USER = "ask-user"
MUST_FIX = "must-fix"
CLEAR = "clear"
ERROR = "error"

KIND_KEY = "decision_kind"  # the state key holding the decision kind (driver_flow_judge_kinds)
PLAN_KEY = "plan"  # the state key holding the feature plan path, plans/<topic>.md, relative to the worktree
MATERIAL_KEY = "message"  # the state key holding the material the decision is made from (the reports or questions)
FOLLOW_UP_KIND = "followup"  # the decision kind of followUpNode (driver_flow_judge_kinds)
TODO = "todo"
TODO_ONLY = "todo-only"  # the verdict holds only todo lines: recorded, and the run proceeds
TODO_KINDS = ("approve", "route", "blocked")  # the verdicts whose todo lines are recorded (followup is recorded by followUpNode)
TODO_PREFIX = "todo "

DECISION_LINE = re.compile(r"^DECISION:\s*(.*)$")
TARGET = r"(?:qa|developer)"  # the roles a must-fix line routes to (agents/flow-judge.md)
ITEM = r"I[0-9]+"  # the item label of a follow-up answer (followUpNode's material)
GRAMMAR = {
	"questions": [re.compile(r"answer Q[0-9]+ \S.*"), re.compile(r"ask-user Q[0-9]+ \S.*")],
	"blocked": [re.compile(rf"must-fix {TARGET} \S.*"), re.compile(r"ask-user \S.*"), re.compile(r"todo \S.*")],
	"approve": [re.compile(r"none"), re.compile(rf"must-fix {TARGET} \S.*"), re.compile(r"todo \S.*")],
	"route": [re.compile(r"none"), re.compile(rf"must-fix {TARGET} \S.*"), re.compile(r"todo \S.*")],
	FOLLOW_UP_KIND: [re.compile(rf"todo {ITEM} \S.*"), re.compile(rf"must-fix {TARGET} {ITEM} \S.*"),
		re.compile(rf"ask-user {ITEM} \S.*")],
}
ITEM_LINE = re.compile(rf"(todo|must-fix {TARGET}|ask-user) ({ITEM}) (\S.*)")  # verb, label, text of a followup line


def decisionsOf(body):
	"""The text after each DECISION: line of the body, in order."""
	found = []
	for line in body.splitlines():
		match = DECISION_LINE.match(line.strip())
		if match:
			found.append(match.group(1).strip())
	return found


def equivalentsOf(report):
	"""The survivors the judge named indistinguishable (equivalent: <file>:<line> <kind> <reason> lines of the body), as
	equivalent_mutants items keyed file:line:kind. A line that does not parse is ignored (the verdict is not changed by it)."""
	prefix = config.driverValue("driver_equivalent_line_prefix")
	items = []
	for line in textOf(report).splitlines():
		text = line.strip()
		if not text.lower().startswith(prefix):
			continue
		parts = text[len(prefix):].split(maxsplit=2)
		if len(parts) != 3:
			continue
		location, kind, reason = parts
		file, _, number = location.rpartition(":")
		if not file or not number.isdigit():
			continue
		items.append({"key": f"{file}:{number}:{kind}", "file": file, "line": int(number), "kind": kind, "reason": reason.strip()})
	return items


def verdictOf(report, kind):
	"""(outcome, message) of a flow-judge report for one decision kind."""
	if kind not in GRAMMAR:
		return ERROR, f"flow-judge: no line grammar for decision kind {kind!r}"
	decisions = decisionsOf(textOf(report))  # whole text: DECISION lines look like header lines to bodyOf
	if not decisions:
		return ERROR, "flow-judge report has no DECISION line"
	for decision in decisions:
		if not any(pattern.fullmatch(decision) for pattern in GRAMMAR[kind]):
			return ERROR, f"flow-judge DECISION line is not a {kind} decision: {decision}"
	if "none" in decisions and len(decisions) > 1:
		return ERROR, "flow-judge DECISION none beside other DECISION lines"
	actionable = [decision for decision in decisions if decision.startswith(("ask-user ", "must-fix "))]
	message = "\n".join(f"DECISION: {decision}" for decision in actionable)
	if any(decision.startswith("ask-user ") for decision in actionable):
		return ASK_USER, message
	if actionable:
		return MUST_FIX, message
	if any(decision.startswith(TODO_PREFIX) for decision in decisions):
		return TODO_ONLY, ""
	return CLEAR, ""


def todoItemsOf(report, kind, clock):
	"""The todo lines of an approve, route or blocked verdict as decided followup_items (decision todo): the run's todo record
	keeps them. Other kinds have their own answer (followUpNode records its own items)."""
	if kind not in TODO_KINDS:
		return []
	return [{"key": f"{kind}:{decision[len(TODO_PREFIX):]}", "review": "", "id": "", "kind": kind, "body": "", "decision": TODO,
		"text": decision[len(TODO_PREFIX):], "date": clock()}
		for decision in decisionsOf(textOf(report)) if decision.startswith(TODO_PREFIX)]


def itemAnswersOf(report):
	"""({label: (verb, text)}, {labels answered more than once}) of a followup report's DECISION lines. The verb is todo,
	"must-fix qa", "must-fix developer" or ask-user. Lines outside the followup grammar are not counted (verdictOf rejects them)."""
	answers, repeated = {}, set()
	for decision in decisionsOf(textOf(report)):
		match = ITEM_LINE.fullmatch(decision)
		if match is None:
			continue
		verb, label, text = match.group(1), match.group(2), match.group(3)
		if label in answers:
			repeated.add(label)
		answers[label] = (verb, text)
	return answers, repeated


def buildPrompt(kind, run, round_, plan, material):
	"""The flow-judge prompt: the decision kind, the run, the round, the feature plan path and the material."""
	template = config.driverValue("driver_flow_judge_prompt_template")
	return template.format(kind=kind, run=run, round=round_, plan=plan, material=material)


def judgeIdentityOf(state):
	"""The identity of one judge call: its decision kind and a digest of its material. The judge runs more than once in a
	round (a blocked stop, then a follow-up); a call of another kind or material never reads this call's evidence."""
	material = state[MATERIAL_KEY].encode("utf-8")
	return {"decision_kind": state[KIND_KEY], "material_sha256": hashlib.sha256(material).hexdigest()}


def flowJudgeNode(runner, evidenceDir, budgetUsd, clock=None):
	"""runner: a RoleRunner (or any object with runRole). evidenceDir: where the role's evidence file goes. budgetUsd: the --max-budget-usd of this role process (injected).

	The state update: flow_judge_outcome (ask-user, must-fix, clear or error), report (the header plus BODY), and message
	(the non-clear DECISION lines; the reason on error; "" on clear), and followup_items when the verdict has todo lines
	(todoItemsOf; clock: () -> the date text of each item, default today). A state without a known decision kind, a feature
	plan path or material is an error and the role does not run.
	"""
	stamp = clock or (lambda: datetime.date.today().isoformat())
	def promptOf(state):
		return buildPrompt(state[KIND_KEY], state["run"], state.get("failed_rounds", 0), state[PLAN_KEY], state[MATERIAL_KEY])

	role = roleNode("flow-judge", runner, evidenceDir, budgetUsd, promptOf, identityOf=judgeIdentityOf)

	def node(state):
		kind = state.get(KIND_KEY)
		if kind not in config.driverValue("driver_flow_judge_kinds"):
			return {"report": {}, "flow_judge_outcome": ERROR,
				"message": f"flow-judge: no known decision kind in the state ({KIND_KEY})"}
		plan = state.get(PLAN_KEY)
		if not isinstance(plan, str) or not plan.strip():
			return {"report": {}, "flow_judge_outcome": ERROR,
				"message": f"flow-judge: no feature plan path in the state ({PLAN_KEY})"}
		material = state.get(MATERIAL_KEY)
		if not isinstance(material, str) or not material.strip():
			return {"report": {}, "flow_judge_outcome": ERROR,
				"message": f"flow-judge: no material in the state ({MATERIAL_KEY})"}
		update = role(state)
		report = update.get("report", {})
		outcome, message = verdictOf(report, kind)
		if outcome == ERROR and update.get("message"):  # the role's own failure reason is the more useful one
			message = update["message"]
		todos = todoItemsOf(report, kind, stamp) if outcome != ERROR else []
		equivalents = equivalentsOf(report) if outcome != ERROR else []
		return {"report": report, "flow_judge_outcome": outcome, "message": message, **sessionUpdate(update),
			**({"followup_items": todos} if todos else {}), **({"equivalent_mutants": equivalents} if equivalents else {})}

	return node


def labelsOf(count):
	return [f"I{number}" for number in range(1, count + 1)]


def followUpMaterialOf(pending, labels):
	"""The followup material: one line per item label (its review, finding id and kind), then each review's report once."""
	itemTemplate = config.driverValue("driver_followup_item_text")
	items = "\n".join(itemTemplate.format(label=label, review=item["review"], id=item["id"], kind=item["kind"])
		for label, item in zip(labels, pending))
	reports = {}
	for item in pending:
		reports.setdefault(item["review"], item.get("body", ""))
	text = "\n\n".join(f"Review {number}:\n{body}" for number, body in reports.items())
	return config.driverValue("driver_followup_material_text").format(items=items, reports=text)


def decidedOf(label, answers, repeated, noAnswer):
	"""(verb, text) of one item label: its one answer, or ask-user with the reason when it has no single answer."""
	if label in answers and label not in repeated:
		return answers[label]
	return ASK_USER, noAnswer


def followUpNode(judge, maxCalls, clock):
	"""The follow-up decision of an approved review (module doc). judge: the flow-judge node (flowJudgeNode). maxCalls: the
	follow-up judge-call bound (its own, apart from the blocked-stop bound). clock: () -> the date text stamped on each decided item.

	The state update: followup_items (the pending items, each now decided: decision todo, must-fix qa, must-fix developer or
	ask-user; text is the judge's item or question; date from the clock), followup_judge_calls (+1 when the judge was called),
	followup_outcome (clear, must-fix or ask-user) and message (the must-fix DECISION lines, or the asks; "" on clear).
	A judge error, a missing answer, a repeated answer and the bound all go to the person as ask-user.
	"""
	noAnswerText = config.driverValue("driver_followup_no_answer_text")

	def node(state):
		pending = [item for item in state.get("followup_items") or [] if not item.get("decision")]
		if not pending:
			return {"followup_outcome": CLEAR, "message": ""}
		labels = labelsOf(len(pending))
		calls = state.get("followup_judge_calls", 0)
		if calls >= maxCalls:
			return settle(pending, labels, {}, set(), clock, config.driverValue("driver_followup_limit_text"), calls)
		material = personDecisionOf(followUpMaterialOf(pending, labels), state)
		update = judge({**state, "decision_kind": FOLLOW_UP_KIND, "message": material})
		if update.get("flow_judge_outcome") == ERROR:
			return settle(pending, labels, {}, set(), clock, update.get("message") or noAnswerText, calls + 1)
		answers, repeated = itemAnswersOf(update.get("report", {}))
		return settle(pending, labels, answers, repeated, clock, noAnswerText, calls + 1)

	return node


def settle(pending, labels, answers, repeated, clock, noAnswer, calls):
	"""The followUpNode update: each pending item decided, the outcome and the message."""
	stamp = clock()
	decided, asks, musts = [], [], []
	for label, item in zip(labels, pending):
		verb, text = decidedOf(label, answers, repeated, noAnswer)
		decided.append({**item, "decision": verb, "text": text, "date": stamp})
		if verb == ASK_USER:
			asks.append(f"{label} review {item['review']} {item['id']}: {text}")
		elif verb.startswith("must-fix "):
			musts.append(f"DECISION: {verb} {item['id']} {text}")
	if asks:
		return {"followup_items": decided, "followup_judge_calls": calls, "followup_outcome": ASK_USER,
			"message": "\n".join(asks + musts)}
	if musts:
		return {"followup_items": decided, "followup_judge_calls": calls, "followup_outcome": MUST_FIX,
			"message": "\n".join(musts)}
	return {"followup_items": decided, "followup_judge_calls": calls, "followup_outcome": CLEAR, "message": ""}


def questionsNode(judge):
	def run(state):
		update = judge({**state, "decision_kind": "questions", "failed_rounds": state["planning_rounds"]})
		if update.get("flow_judge_outcome") != CLEAR:
			return update
		lines = decisionsOf(textOf(update["report"]))
		expected = sorted(line.partition(":")[0] for line in state["message"].splitlines())
		if sorted(line.split()[1] for line in lines) != expected:
			return {**update, "flow_judge_outcome": "error", "message": "missing or duplicate question answers"}
		return {**update, "judge_answers": "\n".join("- " + line.partition(" ")[2] for line in lines)}
	return run
