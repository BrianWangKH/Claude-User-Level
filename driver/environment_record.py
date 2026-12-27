"""The record of one kind's run in its environment, and whether it proves what the merge needs.

recordOf makes it from the two sides' instances; its outcome is what verification_modes finds. standingOf judges one that was
read back against the content of now: the approval, the commit and the base it must be for. It never trusts the stored outcome
alone: the instances and the exit codes are judged again. Plain data in, plain data out.
"""

from typing import NamedTuple

from driver import verification_modes

PASS, FAIL = "pass", "fail"
VERSION = 1  # of the record's format; a record of another one does not stand
MISSING = "missing"  # no record, one for other content, or one this driver can't read: a run is needed
SIDE_KEYS = {"exit", "seconds", "instances", "log_sha256"}
ISOLATION_KEYS = {"profile", "argv_sha256", "filter_sha256", "bwrap", "kernel"}
KEYS = {"version", "run", "topic", "kind", "kind_sha256", "row", "sides", "files", "base", "head", "approval_sha256", "cases",
	"isolation", "programs", "base_side", "candidate_side", "outcome", "finished_at", "exit_codes"}
PROGRAM_KEYS = {"name", "sha256"}
REQUEST_KEYS = ("kind", "kind_sha256", "row", "sides", "files", "exit_codes")  # of the request, kept in the record
SIDE_NAMES = {verification_modes.BASE: "base_side", verification_modes.CANDIDATE: "candidate_side"}


class Standing(NamedTuple):
	state: str  # PASS, FAIL or MISSING
	problems: list


def needsRun(request):
	"""Whether an approved request needs a record too: only one that does nothing but take tests out needs none."""
	return bool(request["cases"]) or not request["removed"]


def problemsOf(cases, sides, codes):
	"""Why the sides ({side name: {"instances", "exit"}}) don't meet the cases' modes. codes: {verdict: exit codes}."""
	base, candidate = (sides.get(key) for key in SIDE_NAMES.values())
	return exitProblems(cases, sides, codes) + verification_modes.runProblems(cases, base["instances"] if base else [],
		candidate["instances"] if candidate else [])


def exitProblems(cases, sides, codes):
	"""The sides whose test command did not end as the modes want. A command that fails although every test passed, or passes
	although one failed, says that its report is not the whole of it."""
	found = []
	for side, key in SIDE_NAMES.items():
		want = verification_modes.wantedExit(cases, side)
		if want and sides.get(key) and sides[key]["exit"] not in codes[want]:
			found.append(f"the test command of the {side} side exited {sides[key]['exit']}, {' or '.join(map(str, codes[want]))} is required")
	return found


def recordOf(request, approval, sides, programs=(), **facts):
	"""request: environment_cases.Run.request(). sides: {side name: its exit, seconds, instances and log_sha256}. programs: name and
	sha256 of each built program both sides were given. facts: run, topic, base, head, isolation, finished_at."""
	cases = [dict(case) for case in approval["cases"]]
	return {**{key: request[key] for key in REQUEST_KEYS}, **facts,
		**dict.fromkeys(SIDE_NAMES.values()), **sides, "version": VERSION, "programs": list(programs),
		"approval_sha256": approval["approval_sha256"], "cases": cases, "outcome": FAIL if problemsOf(cases, sides, request["exit_codes"]) else PASS}


def isInstance(item):
	return isinstance(item, dict) and set(item) == {"id", "verdict", "detail"} and all(isinstance(text, str) for text in item.values())


def isSide(side):
	return (isinstance(side, dict) and set(side) == SIDE_KEYS and type(side["exit"]) is int and isinstance(side["instances"], list)
		and all(isInstance(item) for item in side["instances"]))


def isIsolation(value):
	return isinstance(value, dict) and set(value) == ISOLATION_KEYS


def isPrograms(value):
	return isinstance(value, list) and all(isinstance(item, dict) and set(item) == PROGRAM_KEYS
		and all(isinstance(text, str) for text in item.values()) for item in value)


def areFactsFitting(record):
	"""Whether what the record says of the run as a whole has its shape; the two sides are judged on their own."""
	return (record["outcome"] in (PASS, FAIL) and isinstance(record["sides"], list) and isIsolation(record["isolation"])
		and isPrograms(record["programs"]))


def shapeProblem(record):
	"""Why record is not one this driver wrote, or ""."""
	malformed = "the record is malformed"
	if not isinstance(record, dict) or set(record) != KEYS:
		return malformed
	if record["version"] != VERSION:
		return f"the record has the unknown version {record['version']!r}"
	if not areFactsFitting(record):
		return malformed
	wrong = [side for side, key in SIDE_NAMES.items() if not isExpectedSide(record[key], side in record["sides"])]
	return f"the record's {wrong[0]} side is malformed" if wrong else ""


def isExpectedSide(value, ran):
	return isSide(value) if ran else value is None


def standingOf(record, request, approval, base, head):
	"""The Standing of record for the approved request at the commits base and head. The caller has checked the approval."""
	if record is None:
		return Standing(MISSING, ["there is no run"])
	problem = shapeProblem(record)
	if problem:
		return Standing(MISSING, [problem])
	wanted = {**{key: request[key] for key in REQUEST_KEYS}, "base": base, "head": head,
		"approval_sha256": approval["approval_sha256"], "cases": approval["cases"]}
	other = [key for key, value in wanted.items() if record[key] != value]
	if other:
		return Standing(MISSING, [f"the run was for another {', '.join(other)}"])
	problems = problemsOf(record["cases"], record, request["exit_codes"])
	if problems or record["outcome"] != PASS:
		return Standing(FAIL, problems or ["the run did not pass"])
	return Standing(PASS, [])
