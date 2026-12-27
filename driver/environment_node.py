"""The environment tests in the topic's graph: what is asked of the person, when, and what each answer does.

Three places use it:
- qa_gates (implementation.py): after a qa round's own gates passed, qaStop compares what the round's content needs
  (environment_cases.requiredRuns) with the approval in the state. Anything not approved as it is now stops the run.
- environment_gate (makeGateNode), the step before the merge in every flow: it works out the need from HEAD and the base again,
  never from the state, and lets the run go on only with nothing needed, a record that stands for this HEAD, or, when the topic
  only takes marked tests out, their approval.
- the merge check's facts (factsOf), which read the same things once more.

A stop is described by a view (viewOf): kind of stop, the request it asks to approve, and what the person reads before
answering. waitingOf finds the view of the stop the run waits at. Two answers are not text, so nothing typed into wt resume
can be one: an approval ({kind: approval}) and the end of a test run. answerOf takes them only at the stop they are for and only
for the content that stop shows. No answer passes the gate: it reads the record again.

No role and no judge has a say in this. A stop for an approval or a test run goes to the person directly. After a failed run
the flow judge may only name the role that repairs it, and a report that names a verification mode is an error.
"""

import shlex
from typing import NamedTuple

from driver import (config, environment_cases, environment_config, environment_record, environment_run, git, tested_content,
	verification_modes)
from driver.environment_config import EnvironmentFault

NODE = "environment_gate"
APPROVE, TEST, FAILED, REFUSED, ERROR = "approve", "test", "failed", "refused", "error"
PASS, NONE, REMOVAL = "pass", "none", "removal"  # REMOVAL: marked tests go, approved, and none is left to run
GOES_ON = (PASS, NONE, REMOVAL)
APPROVABLE_AT = (APPROVE, TEST, FAILED)  # another mode can be approved at a later stop too: the record then no longer matches
TESTABLE_AT = (TEST, FAILED)
VIEW = "environment_view"
APPROVAL = "environment_approval"


def approveKey():
	return config.driverValue("driver_environment_resume_keys")["approve"]


def testedKey():
	return config.driverValue("driver_environment_resume_keys")["tested"]


# ---- what a stop shows

def requestsOf(needs):
	return {name: run.request() for name, run in needs.required().items()}


def unapproved(requests, approvals):
	"""The kinds of requests whose approval does not hold."""
	return [name for name, request in requests.items()
		if verification_modes.approvalProblem((approvals or {}).get(name), request)]


def numberedCases(requests):
	"""Every case of the requests in the order a person sees them: their numbers are the ones wt env approve takes."""
	return [(kind, case) for kind in sorted(requests) for case in requests[kind]["cases"]]


def filesOf(cwd, base, requests):
	"""Each file the approval is bound to, with what shows it: a new file its path, any other its difference to the base."""
	paths = sorted({path for request in requests.values() for path in request["files"]})
	atBase = set(git.git(cwd, "ls-tree", "-r", "-z", "--name-only", base).split("\0"))
	command = config.driverValue("driver_environment_diff_command")
	return [{"path": path, "command": command.format(cwd=shlex.quote(str(cwd)), base=base, path=shlex.quote(path)) if path in atBase else ""}
		for path in paths]


def removedOf(requests, approvals):
	"""The tests the topic takes out of a kind, with the reason once everything is approved."""
	reasons = {} if unapproved(requests, approvals) else {(kind, case["id"]): case["reason"] for kind in requests
		for case in approvals[kind]["removed"]}
	return [{"kind": kind, "id": case, "reason": reasons.get((kind, case), "")} for kind in sorted(requests)
		for case in requests[kind]["removed"]]


def modesOf(requests, approvals):
	"""{case id: its approved mode}, {} unless everything is approved."""
	if unapproved(requests, approvals):
		return {}
	return {case["id"]: case["mode"] for kind in requests for case in approvals[kind]["cases"]}


class Place(NamedTuple):
	cwd: str
	base: str
	head: str  # "" while the content is not committed


def viewOf(status, place, needs, approvals=None, problems=()):
	"""What a stop shows the person, as plain data for the status document."""
	cwd, base, head = place
	requests = requestsOf(needs)
	modes = modesOf(requests, approvals)
	shown = config.driverValue("driver_environment_shown_paths_max_count")
	changed = environment_cases.changedPaths(cwd, base, head) if head else []
	return {"status": status, "requests": requests, "base": base, "head": head, "problems": list(problems),
		"cases": [{"number": number, "kind": kind, "id": case, "new": needs.runs[kind].rows[case] == environment_cases.NEW,
			"mode": modes.get(case, "")} for number, (kind, case) in enumerate(numberedCases(requests), 1)],
		"files": filesOf(cwd, base, requests),
		"removed": removedOf(requests, approvals),
		"calls": sorted({call for name in needs.tested() for call in needs.kinds[name].openCalls}),
		"changed": changed[:shown], "changed_count": len(changed)}


def caseLines(view):
	return "\n".join(f"  {case['number']}. {case['id']} ({'new' if case['new'] else 'changed, or something it uses changed'}"
		+ (f", {case['mode']}" if case["mode"] else "") + ")" for case in view["cases"])


def fileLines(view):
	return "\n".join(f"  {item['path']}: {item['command'] or 'new file'}" for item in view["files"])


def removedLines(view):
	return "\n".join(f"  - {item['id']} ({item['reason'] or item['kind']})" for item in view["removed"])


def changedLines(view):
	more = view["changed_count"] - len(view["changed"])
	return "\n".join([f"  {path}" for path in view["changed"]] + ([f"  and {more} more"] if more > 0 else []))


def textOf(view, topic):
	"""The stop's message."""
	if view["status"] == APPROVE:
		return approveText(view, topic)
	removed = config.driverValue("driver_environment_removed_text").format(removed=removedLines(view)) if view["removed"] else ""
	return runText(view, topic) + removed


def approveText(view, topic):
	"""What an approval would cover: the tests to run, the tests that go, or both."""
	parts = []
	if view["cases"]:
		parts.append(config.driverValue("driver_environment_approve_text").format(cases=caseLines(view),
			kinds=", ".join(sorted({case["kind"] for case in view["cases"]})), topic=topic))
	if view["removed"]:
		parts.append(config.driverValue("driver_environment_removal_text").format(removed=removedLines(view), topic=topic))
	return "\n".join([*parts, config.driverValue("driver_environment_files_text").format(files=fileLines(view))])


def runText(view, topic):
	if view["status"] == TEST:
		return config.driverValue("driver_environment_test_text").format(head=view["head"], base=view["base"], topic=topic,
			calls=", ".join(view["calls"]), cases=caseLines(view), changed=changedLines(view))
	return config.driverValue("driver_environment_failed_text").format(head=view["head"],
		problems="\n".join(f"  {problem}" for problem in view["problems"]))


def errorText(error):
	return config.driverValue("driver_environment_error_text").format(error=error)


def modeNamedText(role):
	return config.driverValue("driver_environment_mode_named_text").format(role=role)


# ---- the qa round

def markablePaths(kinds, cases):
	"""The files of cases that a kind can mark: a case of another language has no mark, and its id no path here."""
	extensions = tuple({extension for kind in kinds.values() for extension in kind.extensions})
	return {path for path in (case.split("::")[0] for case in cases) if path.endswith(extensions)}


def splitCases(cwd, base, cases):
	"""The cases of a qa round without a declared mark: only these can be red in a gate. The marks are read from the worktree,
	as the round's cases are."""
	kinds = environment_config.kindsAt(cwd, base)
	if not kinds:
		return cases
	markers = {kind.marker: name for name, kind in kinds.items()}
	marked = set()
	for path in markablePaths(kinds, cases):
		with open(f"{cwd}/{path}", encoding="utf-8") as handle:
			marked.update(environment_cases.markedIn(path, handle.read(), markers))
	return [case for case in cases if case not in marked]


def qaStop(state, base, tree):
	"""(reason, evidence) of the stop a qa round's content (tree) needs, or None. A report that names a mode is a fault: qa
	can only request."""
	cwd = state["cwd"]
	needs = environment_cases.requiredRuns(cwd, base, tree)
	requests = requestsOf(needs)
	if requests and verification_modes.namedIn(state.get("report")):
		raise EnvironmentFault(modeNamedText("qa"))
	if not unapproved(requests, state.get(APPROVAL)):
		return None
	view = viewOf(APPROVE, Place(cwd, base, ""), needs)
	return textOf(view, state.get("topic") or state["run"]), {VIEW: view}


def approvedStop(stop, approvals):
	"""Whether stop asked for an approval that approvals now hold: the round then goes on at its gates."""
	view = (stop.get("evidence") or {}).get(VIEW)
	return bool(view) and view["status"] == APPROVE and not unapproved(view["requests"], approvals)


# ---- the step before the merge

def judged(state, base, head):
	"""(status, message, view) of the topic's HEAD."""
	cwd = state["cwd"]
	needs = environment_cases.requiredRuns(cwd, base, head)
	if not requestsOf(needs):
		return NONE, "", {}
	refusal = needs.refusal()
	if refusal:
		return REFUSED, refusal, {}
	if head != state.get("checked_head"):
		raise EnvironmentFault(f"HEAD is {head}, the gates checked {state.get('checked_head')}")
	return judgedNeeds(state, needs, Place(cwd, base, head))


def judgedNeeds(state, needs, place):
	"""judged for a HEAD that needs an approval, a run or both."""
	requests, approvals, topic = requestsOf(needs), state.get(APPROVAL) or {}, state.get("topic") or state["run"]
	if unapproved(requests, approvals):
		view = viewOf(APPROVE, place, needs)
		return APPROVE, textOf(view, topic), view
	if not needs.tested():
		return REMOVAL, "", viewOf(REMOVAL, place, needs, approvals)
	tested = {kind: request for kind, request in requests.items() if environment_record.needsRun(request)}
	status, problems = recordsStanding(state["run"], tested, approvals, place)
	view = viewOf(status, place, needs, approvals, problems)
	return status, "" if status == PASS else textOf(view, topic), view


def recordsStanding(run, requests, approvals, place):
	"""(status, problems) of the records of every kind: a missing one before a failed one, PASS only when all hold."""
	records = environment_run.readRecords(environment_run.runDirOf(run), requests)
	standings = {kind: environment_record.standingOf(records[kind], request, approvals[kind], place.base, place.head)
		for kind, request in requests.items()}
	problems = [f"{kind}: {problem}" for kind, standing in standings.items() for problem in standing.problems]
	states = {standing.state for standing in standings.values()}
	if states == {environment_record.PASS}:
		return PASS, []
	return (FAILED if states <= {environment_record.PASS, environment_record.FAIL} else TEST), problems


def makeGateNode(baseRef=None):
	"""The environment_gate node: environment_status, the view of its stop and the message."""
	def node(state):
		try:
			base = git.baseCommit(state["cwd"], baseRef)
			head = git.git(state["cwd"], "rev-parse", "HEAD").strip()
			status, message, view = judged(state, base, head)
		except (EnvironmentFault, git.GitError, OSError) as error:
			status, message, view = ERROR, errorText(error), {}
		return {"environment_status": status, "message": message, VIEW: view,
			"environment_result": resultOf(state, view) if status in (PASS, FAILED, REMOVAL) else {}}

	return node


def resultOf(state, view):
	"""What the execution report keeps of a judged run (it outlives the record): per kind the outcome, seconds, and each
	case's mode and reason with the approval's time. A kind whose tests only go has the approval and no outcome."""
	approvals, requests = state[APPROVAL], view["requests"]
	records = environment_run.readRecords(environment_run.runDirOf(state["run"]), [kind for kind in requests
		if environment_record.needsRun(requests[kind])])
	kept = {kind: verification_modes.reportOf(approvals[kind]) for kind in requests if kind not in records}
	return {**kept, **{kind: {**verification_modes.reportOf(approvals[kind]), "outcome": record["outcome"], "head": record["head"],
		"seconds": round(sum((record[key] or {}).get("seconds", 0) for key in environment_record.SIDE_NAMES.values()), 1)}
		for kind, record in records.items() if isinstance(record, dict) and record.get("outcome")}}


# ---- the person's answers

def waitingOf(state):
	"""The view of the stop the run waits at, {} when it is no stop of the environment tests with one."""
	if state.get("last_node") == NODE:
		view = state.get(VIEW) or {}
		return view if state.get("environment_status") not in GOES_ON else {}
	if state.get("last_node") == "implementation":
		stop = (state.get("implementation_state") or {}).get("implementation_stop") or {}
		return (stop.get("evidence") or {}).get(VIEW) or {}
	return {}


def takesWords(state):
	"""Whether the stop is the gate's own request for an approval: any words then go to the role that writes the tests."""
	return state.get("last_node") == NODE and state.get("environment_status") == APPROVE


def approvalOf(state, answer):
	"""The approvals of a structured answer when they are for exactly what the stop shows, else None."""
	view = waitingOf(state)
	approvals = answer.get(approveKey()) if isinstance(answer, dict) and set(answer) == {approveKey()} else None
	if not view or view["status"] not in APPROVABLE_AT or not isinstance(approvals, dict):
		return None
	return approvals if set(approvals) == set(view["requests"]) and not unapproved(view["requests"], approvals) else None


def isTested(state, answer):
	"""Whether a structured answer is the end of a test run of the HEAD the gate shows. It says nothing of the result."""
	view = waitingOf(state)
	return (isinstance(answer, dict) and set(answer) == {testedKey()} and bool(view) and state.get("last_node") == NODE
		and view["status"] in TESTABLE_AT and answer[testedKey()] == {"head": view["head"]})


def accepts(state):
	return lambda answer: approvalOf(state, answer) is not None or isTested(state, answer)


def approvalText(approvals):
	"""The approval as the words the run keeps as its decision, each case with its mode, each removal as one."""
	return "approved: " + "; ".join(text for kind in sorted(approvals) for text in (
		*(f"{case['id']} {case['mode']}" for case in approvals[kind]["cases"]),
		*(f"removal of {case['id']}" for case in approvals[kind]["removed"])))


def approvalsFor(view, modes, reason, at):
	"""{kind: approval} for the requests of view. modes: {case id: mode}. ValueError as verification_modes.approve."""
	return {kind: verification_modes.approve(request, {case: mode for case, mode in modes.items() if case in request["cases"]},
		reason, at) for kind, request in view["requests"].items()}


def currentRequests(cwd, baseRef=None):
	"""The requests of the content the next commit will hold: the qa round's uncommitted tests, or HEAD in a clean worktree."""
	with tested_content.exported(cwd) as content:
		return requestsOf(environment_cases.requiredRuns(cwd, git.baseCommit(cwd, baseRef), content.tree))


# ---- the merge check's facts

def factsOf(cwd, run, base, head):
	"""What merge_checks.checkEnvironment reads: the requests of head and the records. None for both when they can't be read."""
	try:
		requests = requestsOf(environment_cases.requiredRuns(cwd, base, head))
		return {"environment_required": requests, "environment_base": base,
			"environment_records": environment_run.readRecords(environment_run.runDirOf(run), requests)}
	except (EnvironmentFault, git.GitError, OSError):
		return {"environment_required": None, "environment_base": None, "environment_records": None}
