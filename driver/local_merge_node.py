"""The local merge node of the driver: merges a checked branch into the main checkout's target branch, in local mode.

The git work is merge_git (runFacts, runMerge), in Python: the facts node calls runFacts and maps its JSON to the state
keys merge_checks reads; the merge node calls runMerge only after the route said merge. The judgements stay in
merge_checks (the route); this module decides no check.

The runners are injected with the signatures of merge_git.runFacts and merge_git.runMerge. Each returns a Run (code,
stdout, stderr) in the merge-gate CLI's JSON shape. A body that is not the one expected, or an exit code that is not
one of driver_merge_gate_exit_codes, is an error (GateError), never a default that would let a check pass.

Facts node (makeFactsNode): writes FACT_KEYS and facts_error. Every field of the facts JSON must be present with the
type the CLI gives it, the status must be "ok", and each echoed argument must be the one sent. An error nulls every fact,
so every check fails. A missing target record is no error: the facts stay null and the route refuses.

Merge node (makeMergeNode): the flow mode first (flowModeOf must return driver_local_merge_flow_mode; the default reader
returns None, so nothing merges until a reader is injected). Then facts_error (an error nulls every fact, the target
included, so it comes before the target check and is never hidden as a refusal). Then the idempotency answer of the facts
(already_merged: the CLI's test, reported as merged with nothing done), then the route (merge_checks.mergeRoute). Only
then runMerge: exit 0 merged, exit 1 refused (its reason), any other exit or body an error.

Outcomes: merged (the merge commit's sha, "already merged" message when nothing was done), held (refused only by the
person-review hold, check 5: a person's approval decides it, no judge), refused, error. Only merged counts as a merge.

State keys read: cwd (the worktree), main_dir (the main checkout), target, checked_head, review_head,
head, branch, already_merged, facts_error, topic (optional: the merge record's topic, else the branch name), and every
key merge_checks reads. State keys written: FACT_KEYS and facts_error (facts node); merge_status, merge_commit, message
(merge node).
"""

import json
from typing import NamedTuple

from driver import config, environment_node, merge_checks, merge_git, merge_origin_node

MERGED = "merged"
REFUSED = "refused"
HELD = "held"  # refused only because a person must review it (check 5 alone): the run stops for the person, no judge
ERROR = "error"
ALREADY_MERGED = "already merged: nothing to do"
FACT_KEYS = ("target", "head", "branch", "main_branch", "target_contained", "worktree_dirty", "changed_paths",
	"changed_since_review", "held_paths", "held_blobs", "added_urls", "quality_config", "already_merged",
	"environment_required", "environment_records", "environment_base")


class MergeResult(NamedTuple):
	status: str
	commit: str  # the merge commit's sha when merged, else ""
	message: str  # "" when merged with a new commit; the reason otherwise


class GateRun(NamedTuple):
	code: int
	stdout: str
	stderr: str


class GateError(Exception):
	"""The binary could not run or timed out, or its exit code or body is not the one the node expects."""


def defaultFlowMode(worktree):
	"""No flow-mode reader is wired: the mode is unknown, so the node refuses (fail closed)."""
	return None


def _text(value):
	return isinstance(value, str) and value != ""


def _flag(value):
	return isinstance(value, bool)


def _texts(value):
	return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _dictOf(value):
	return isinstance(value, dict)


def _alreadyOf(value):
	return isinstance(value, dict) and set(value) == {"target", "commit"} and _text(value["target"]) and _text(value["commit"])


def _maybe(check):
	return lambda value: value is None or check(value)


FACT_FIELDS = {
	"target": _text,
	"head": _text,
	"branch": _maybe(_text),
	"base": _text,
	"main_branch": _maybe(_text),
	"main_head": _text,
	"target_contained": _flag,
	"merge_run_needed": _flag,
	"already_merged": _maybe(_alreadyOf),
	"worktree_clean": _flag,
	"leftovers": _texts,
	"changed_paths": _texts,
	"held_paths": _texts,
	"held_blobs": _dictOf,
	"added_urls": _texts,
	"quality_file": _maybe(_dictOf),
	"detected_languages": _texts,
	"gate_present": _flag,
	"exclude": _texts,
	"auto_merge_hold": _texts,
	"reviewed_head": _maybe(_text),
	"changed_since_review": _maybe(_texts),
	"hand_resolved_merges": _maybe(_texts),
}


def _exitCodes():
	return config.exitCodeMap("driver_merge_gate_exit_codes")


def _jsonObject(text, name):
	try:
		value = json.loads(text)
	except ValueError:
		raise GateError(f"{name}: the output is not JSON")
	if not isinstance(value, dict):
		raise GateError(f"{name}: the output is not a JSON object")
	return value


def _reasonOf(run):
	"""The reason the binary gave: its JSON "reason", else its stderr, else the exit code."""
	try:
		body = json.loads(run.stdout)
	except ValueError:
		body = None
	if isinstance(body, dict) and _text(body.get("reason")):
		return body["reason"]
	return run.stderr.strip() or f"exit {run.code} with no reason"


def factsOf(run, target, reviewedHead):
	"""The facts JSON of a `merge-gate facts` run, checked field by field (module doc); a GateError when it is not the
	one expected."""
	if run.code != _exitCodes()["done"]:
		raise GateError(f"merge-gate facts: exit {run.code}: {_reasonOf(run)}")
	facts = _jsonObject(run.stdout, "merge-gate facts")
	if facts.get("status") != "ok":
		raise GateError(f"merge-gate facts: status {facts.get('status')!r}")
	for name, valid in FACT_FIELDS.items():
		if name not in facts:
			raise GateError(f"merge-gate facts: {name} is missing")
		if not valid(facts[name]):
			raise GateError(f"merge-gate facts: {name} has an unexpected type or value")
	for name, sent in (("target", target), ("reviewed_head", reviewedHead)):
		if facts[name] != sent:
			raise GateError(f"merge-gate facts: {name} is {facts[name]!r}, not {sent!r} as sent")
	if facts["worktree_clean"] != (facts["leftovers"] == []):
		raise GateError("merge-gate facts: worktree_clean disagrees with leftovers")
	if (facts["changed_since_review"] is None) != (reviewedHead is None):
		raise GateError("merge-gate facts: changed_since_review is not the one the reviewed head asks for")
	if (facts["hand_resolved_merges"] is None) != (reviewedHead is None):
		raise GateError("merge-gate facts: hand_resolved_merges is not the one the reviewed head asks for")
	if facts["already_merged"] is not None and facts["already_merged"]["target"] != target:
		raise GateError("merge-gate facts: already_merged names another target")
	return facts


def gatherFacts(state, runner, environment):
	"""The facts node's update: FACT_KEYS from runner (merge_git.runFacts by default; state's cwd is the worktree,
	main_dir the main checkout) and from environment (environment_node.factsOf by default) for the same base and head."""
	worktree, mainDir = state["cwd"], state["main_dir"]
	target = merge_origin_node.readTarget(worktree)
	if not target:
		return {key: None for key in FACT_KEYS}
	reviewed = state.get("review_head") or None
	facts = factsOf(runner(worktree, mainDir, target, reviewed), target, reviewed)
	return {
		"target": facts["target"],
		"head": facts["head"],
		"branch": facts["branch"],
		"main_branch": facts["main_branch"],
		"target_contained": facts["target_contained"],
		"worktree_dirty": facts["leftovers"],
		"changed_paths": facts["changed_paths"],
		"changed_since_review": facts["changed_since_review"],
		"held_paths": facts["held_paths"],
		"held_blobs": facts["held_blobs"],
		"added_urls": facts["added_urls"],
		"quality_config": facts["quality_file"],
		"already_merged": facts["already_merged"],
		**environment(worktree, state["run"], facts["base"], facts["head"]),
	}


def makeFactsNode(runner=None, environment=environment_node.factsOf):
	"""The facts node: writes FACT_KEYS and facts_error. An error nulls every fact, so every check fails closed."""
	run = runner or merge_git.runFacts

	def node(state):
		try:
			return {**gatherFacts(state, run, environment), "facts_error": ""}
		except GateError as error:
			return {**{key: None for key in FACT_KEYS}, "facts_error": f"the git facts could not be read: {error}"}

	return node


def mergeResultOf(run, target):
	"""The merge CLI's run as a MergeResult: exit 0 merged, exit 1 refused with its reason; any other exit, or a body that
	is not the one expected, is a GateError."""
	codes = _exitCodes()
	if run.code == codes["done"]:
		body = _jsonObject(run.stdout, "merge-gate merge")
		if body.get("status") != "merged" or not _text(body.get("commit")) or body.get("target") != target \
				or not isinstance(body.get("already"), bool):
			raise GateError("merge-gate merge: the merged body is not the one expected")
		return MergeResult(MERGED, body["commit"], ALREADY_MERGED if body["already"] else "")
	if run.code == codes["refused"]:
		body = _jsonObject(run.stdout, "merge-gate merge")
		if body.get("status") != "refused" or not _text(body.get("reason")):
			raise GateError("merge-gate merge: the refused body is not the one expected")
		return MergeResult(REFUSED, "", body["reason"])
	raise GateError(f"merge-gate merge: exit {run.code}: {_reasonOf(run)}")


def mergeWith(state, runner):
	"""The merge of the checked head (merge_git.runMerge by default), after the route said merge: a MergeResult."""
	worktree, mainDir = state["cwd"], state["main_dir"]
	target, checked = state["target"], state["checked_head"]
	branch = state.get("branch")
	if not branch:
		return MergeResult(REFUSED, "", "the worktree is on no branch")
	topic = state.get("topic") or branch
	try:
		return mergeResultOf(runner(worktree, mainDir, target, checked, topic, run=state["run"]), target)
	except GateError as error:
		return MergeResult(ERROR, "", str(error))


def runLocalMerge(state, runner, flowModeOf):
	"""The merge node's decision as a MergeResult (module doc): mode, target, idempotency, facts, route, then the merge."""
	if flowModeOf(state["cwd"]) != config.driverValue("driver_local_merge_flow_mode"):
		return MergeResult(REFUSED, "", "the topic is not in local mode: no merge")
	if state.get("facts_error"):
		return MergeResult(ERROR, "", state["facts_error"])
	target, checked = state.get("target"), state.get("checked_head")
	if not target or not checked:
		return MergeResult(REFUSED, "", "no target branch or checked commit in the state")
	already = state.get("already_merged")
	if already and state.get("head") == checked and already["target"] == target:
		return MergeResult(MERGED, already["commit"], ALREADY_MERGED)
	if merge_checks.mergeRoute(state) != merge_checks.ROUTE_MERGE:
		reason = merge_checks.refusalText(merge_checks.failedChecks(state))
		return MergeResult(HELD if merge_checks.holdOnly(state) else REFUSED, "", reason)
	return mergeWith(state, runner)


def makeMergeNode(runner=None, flowModeOf=defaultFlowMode):
	"""The merge node: writes merge_status (merged, refused or error), merge_commit and message. Only merged counts as a
	merge; refused and error never pass."""
	run = runner or merge_git.runMerge

	def node(state):
		result = runLocalMerge(state, run, flowModeOf)
		return {"merge_status": result.status, "merge_commit": result.commit, "message": result.message}

	return node
