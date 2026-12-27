"""The verification contracts a person can approve for a test, and what decides whether a run met one.

| mode        | base  | candidate | meaning                                                                        |
|-------------|-------|-----------|--------------------------------------------------------------------------------|
| red-green   | red   | green     | new behaviour or a repaired defect: the test fails without the change          |
| green-green | green | green     | a rewritten test, or cover for behaviour the base has: it holds for both        |
| green       | -     | green     | an unchanged, already approved test of a changed implementation                |

Base is the base implementation with the change's test files, candidate the change itself: both sides run the same tests.
MODES is the only place that says which verdict a side wants. A run is judged per case and per instance (one parameter set
of a test): each instance must have the wanted verdict on every side its mode has, and both sides must report the same
instances. A mode, verdict or shape this module does not know is a problem, never a pass.

A test that is taken out has no mode and no verdict: nothing shows that its loss is right. Content that takes tests out lists their
ids under "removed", and the approval holds each with the reason.

An approval is a person's: approve() binds it to the whole content it was given for (a dict whose "cases" are the test ids),
to the mode and to the reason, by a hash. approvalProblem() says why it does not hold for some content. No role chooses a mode: a
report that names one is refused by its caller (namedIn). The module decides on plain data; it reads no file and runs nothing.
"""

import hashlib
import json
import re

from driver import config

RED, GREEN, ERROR = "red", "green", "error"  # the verdicts of one instance; an error is a skip, a crash, any other failure
BASE, CANDIDATE = "base", "candidate"
SIDES = (BASE, CANDIDATE)
RED_GREEN, GREEN_GREEN, ONLY_GREEN = "red-green", "green-green", "green"
MODES = {RED_GREEN: (RED, GREEN), GREEN_GREEN: (GREEN, GREEN), ONLY_GREEN: (None, GREEN)}
APPROVABLE = (RED_GREEN, GREEN_GREEN)
DEFAULT = RED_GREEN
TWO_SIDED_NAME = re.compile(r"(?<![\w-])(?:red|green)-green(?![\w-])", re.IGNORECASE)
MODE_FIELD = re.compile(r"(?:^|[-_ ])MODE$", re.IGNORECASE)
CASES, REMOVED, HASH, TIME = "cases", "removed", "approval_sha256", "approved_at"


def digest(value):
	"""The SHA-256 of a value's canonical JSON."""
	text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
	return hashlib.sha256(text.encode("utf-8")).hexdigest()


def wanted(mode, side):
	"""The verdict mode wants on side, or None when the mode does not run that side."""
	return MODES[mode][SIDES.index(side)]


def wantedExit(cases, side):
	"""What the test command of a side must end with for these cases: RED when one of them must fail there, else GREEN; None when
	no case runs there."""
	verdicts = {wanted(case["mode"], side) for case in cases if isMode(case["mode"])} - {None}
	return RED if RED in verdicts else GREEN if verdicts else None


def isMode(mode, allowed=tuple(MODES)):
	return isinstance(mode, str) and mode in allowed


def instancesOf(case, instances):
	"""The instances of one case: its own id, or its id followed by a parameter set."""
	opener = case + config.driverValue("driver_red_check_parameter_open")
	return [item for item in instances if item["id"] == case or item["id"].startswith(opener)]


def sideProblems(case, side, want, instances):
	if want is None:
		return [f"{case}: ran on the {side} side, which its mode does not have"] if instances else []
	if not instances:
		return [f"{case}: no result on the {side} side"]
	return [f"{item['id']}: {item['verdict']} on the {side} side, {want} is required"
		+ (f" ({item['detail']})" if item.get("detail") else "") for item in instances if item["verdict"] != want]


def caseProblems(case, mode, base, candidate):
	"""Why the instances of one case do not meet its mode, [] when they do."""
	if not isMode(mode):
		return [f"{case}: {mode!r} is not a verification mode"]
	found = []
	for side, instances in ((BASE, base), (CANDIDATE, candidate)):
		found += sideProblems(case, side, wanted(mode, side), instances)
	if wanted(mode, BASE) is not None:
		names = [{item["id"] for item in instances} for instances in (base, candidate)]
		found += [f"{name}: on one side only" for name in sorted(names[0] ^ names[1]) if all(names)]
	return found


def strangeResults(cases, side, instances):
	"""The results of one side that belong to no case, or are there twice."""
	names = [item["id"] for item in instances]
	own = {item["id"] for case in cases for item in instancesOf(case["id"], instances)}
	return [f"{name}: a result of no approved case on the {side} side" for name in sorted(set(names) - own)] + [
		f"{name}: more than one result on the {side} side" for name in sorted({name for name in names if names.count(name) > 1})]


def runProblems(cases, base, candidate):
	"""Why a run did not meet the modes of its cases ({"id", "mode", ...} each), [] when it did. base and candidate: every
	instance ({"id", "verdict", "detail"}) of that side."""
	found = [] if cases else ["no case was run"]
	for side, instances in ((BASE, base), (CANDIDATE, candidate)):
		found += strangeResults(cases, side, instances)
	for case in cases:
		found += caseProblems(case["id"], case["mode"], instancesOf(case["id"], base), instancesOf(case["id"], candidate))
	return found


def approve(content, chosen, reason, at):
	"""The approval of content: each of its cases with its mode (chosen: {case id: mode}, else DEFAULT) and the reason, the time
	at and the hash over all but the time. ValueError for a mode that can't be approved, a case content has not, or no reason."""
	if not isinstance(reason, str) or not reason.strip():
		raise ValueError("an approval needs a reason")
	strange = sorted(set(chosen) - set(content[CASES]))
	if strange:
		raise ValueError(f"not a case of this approval: {', '.join(strange)}")
	wrong = sorted({repr(mode) for mode in chosen.values() if not isMode(mode, APPROVABLE)})
	if wrong:
		raise ValueError(f"{', '.join(wrong)} is not a mode to approve (one of {', '.join(APPROVABLE)})")
	bound = {**content, CASES: [{"id": case, "mode": chosen.get(case, DEFAULT), "reason": reason.strip()} for case in content[CASES]]}
	if REMOVED in content:
		bound[REMOVED] = [{"id": case, "reason": reason.strip()} for case in content[REMOVED]]
	return {**bound, TIME: at, HASH: digest(bound)}


def isApprovedCase(case):
	return isinstance(case, dict) and set(case) == {"id", "mode", "reason"} and isMode(case["mode"], APPROVABLE)


def isApprovedList(cases):
	return isinstance(cases, list) and all(isApprovedCase(case) for case in cases)


def isRemovedList(removed):
	return isinstance(removed, list) and all(isinstance(case, dict) and set(case) == {"id", "reason"} for case in removed)


def contentOf(bound):
	"""The content an approval was given for: its cases and removals without what the person added."""
	return {key: [case["id"] for case in value] if key in (CASES, REMOVED) else value for key, value in bound.items()}


def approvalProblem(approval, content):
	"""Why approval does not hold for content, "" when it does."""
	if not isinstance(approval, dict) or not approval.get(HASH):
		return "nothing is approved"
	bound = {key: value for key, value in approval.items() if key not in (HASH, TIME)}
	if not isApprovedList(bound.get(CASES)) or not isRemovedList(bound.get(REMOVED, [])) or digest(bound) != approval[HASH]:
		return "the stored approval is not one this driver wrote"
	if contentOf(bound) != content:
		return "the approval is for other content"
	return ""


def namedIn(report):
	"""Whether a role's report ({field: text}) names a mode: a field called a mode, or the name of a two-sided one in a value."""
	return any(MODE_FIELD.search(str(key)) or TWO_SIDED_NAME.search(str(value)) for key, value in (report or {}).items())


def reportOf(approval):
	"""What a run's report keeps of an approval: when it was given, and each case with its mode and reason, and each
	test taken out with the reason."""
	removed = [dict(case) for case in approval.get(REMOVED, [])]
	return {TIME: approval[TIME], CASES: [dict(case) for case in approval[CASES]], **({REMOVED: removed} if removed else {})}
