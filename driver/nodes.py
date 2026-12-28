"""Reusable node kinds: one per agent role, one per gate, one commit node, one per interrupt kind.

The driver owns the commit: the developer role never commits, and the commit node makes the round commit after a DONE
developer report, from the classified changes (secret-like files and paths outside the write scope stop the round).
A role node runs in this order, under the worktree lock (a lock file in the common git dir):
1. valid evidence for this run, role, round and cwd exists: return the recorded report;
2. the round's commit already exists (found by its trailers after the base commit): rebuild the report from it;
3. otherwise record the .git pointer, run the role (continuing the session the state's sessions key holds for it, when
   any; a failed continued run is run once more fresh), and compare the pointer: a change refuses the round.
Evidence that is truncated, empty, of another schema, or written for another run, role, round or cwd is not trusted:
it counts as missing, so a damaged file never wedges a resume. A lock held elsewhere, a git error, or a refused
pointer is a needs-decision with its reason, never an exception out of the node.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile

from langgraph.types import interrupt

from driver import (
	commit_node,
	config,
	decisions,
	git,
	merge_origin_node,
	plan_branch,
	red_check,
	role_guard,
)
from driver.adapter import STATUS_DONE, RoleRunner
from driver.git import GitError, GuardUnreadable
from driver.run_status import validateRunId


class EvidenceRejected(Exception):
	"""An evidence file that is unreadable, of another schema, or written for another run, role, round or cwd."""


class RunLocked(Exception):
	"""Another process holds the driver lock of this worktree."""


def holdRootOf(holdRoot=None):
	return os.path.expanduser(holdRoot or config.driverValue("driver_code_reviewer_plans_hold_root"))


def holdPathOf(cwd, root):
	"""The held copy of cwd's plans directory: <root>/<sha256 of the worktree's resolved path>/<plans name>. Keyed by the
	path, not the name, so two worktrees never share a held copy."""
	digest = hashlib.sha256(os.path.realpath(cwd).encode("utf-8")).hexdigest()
	return os.path.join(root, digest, config.driverValue("driver_create_worktree_plan_dir"))


def heldPlanNote(cwd):
	"""Where the plan also is: a code review that is running, or was killed, holds a copy (code_reviewer_node.py)."""
	held = holdPathOf(cwd, holdRootOf())
	return config.driverValue("driver_held_plan_note_text").format(held=held) if os.path.lexists(held) else ""


def planFingerprintError(state):
	"""Check the protected topic plan. Old checkpoints may adopt the main plan only when its bytes still match the delivered copy.
	The error names the held copy when a code review left or has one."""
	error = planProblem(state)
	return error + heldPlanNote(state["cwd"]) if error else ""


def planProblem(state):
	path = protectedPathOf(state)
	if not path:
		return ""
	reason = config.driverValue("driver_plan_setup_reason")
	try:
		with open(path, "rb") as handle:
			content = handle.read()
	except OSError as error:
		return f"{reason}: protected plan cannot be read at {path}: {error}"
	return planContentProblem(state, path, content)


def planContentProblem(state, path, content):
	"""Check the very bytes a role will receive, including for pre-fingerprint checkpoints."""
	fingerprint = state.get("plan_fingerprint")
	if not fingerprint:
		return legacyPlanProblem(state, path, content)
	if hashlib.sha256(content).hexdigest() != fingerprint:
		reason = config.driverValue("driver_plan_setup_reason")
		return f"{reason}: protected plan {path} was changed or removed; restore the owner-authored plan before resuming"
	return ""


def protectedPathOf(state):
	"""The topic plan to check, or None: the state's own path, else the delivered copy's place in an old checkpoint."""
	path = state.get("protected_plan")
	if path or not (state.get("topic") and state.get("main_dir")):
		return path
	relative = os.path.join(config.driverValue("driver_create_worktree_plan_dir"), f"{state['topic']}.md")
	if state.get("plan_fingerprint") or state.get("plan") == relative:  # the latter: a pre-fingerprint checkpoint
		return os.path.join(state["cwd"], relative)
	return None


def legacyPlanProblem(state, path, content):
	"""A checkpoint from before this protection is reusable only if its worktree copy exactly matches the trusted main plan."""
	reason = config.driverValue("driver_plan_setup_reason")
	try:
		source = plan_branch.planFileOf(state["main_dir"], state["topic"])
		with open(source, "rb") as handle:
			trusted = handle.read()
	except (KeyError, OSError) as error:
		return f"{reason}: legacy run has no usable trusted plan source: {error}"
	if content != trusted:
		return f"{reason}: legacy run plan {path} differs from trusted source {source}; restart from owner-authored plan"
	return ""


def planGuard(node, resultKey, errorValue):
	"""Stop a state-changing worktree action when the protected topic plan is not intact."""
	def guarded(state):
		error = planFingerprintError(state)
		if error:
			return {resultKey: errorValue, "message": error}
		return node(state)
	return guarded


def evidenceIdentity(state, role):
	identity = {"run": validateRunId(state["run"]), "role": role, "round": state.get("failed_rounds", 0),
		"cwd": state["cwd"]}
	if state.get("plan_fingerprint"):
		identity["plan_fingerprint"] = state["plan_fingerprint"]
	if state.get("merge_attempt"):  # a merge-conflict round is its own round: an earlier round's report never answers it
		identity["merge_attempt"] = state["merge_attempt"]
	if state.get("merge_rerun_count"):  # a review or a developer run after a merge moved HEAD is not the run before that move
		identity["merge_rerun"] = state["merge_rerun_count"]
	if state.get("answers"):  # a run after the person's answer to a stop is a new attempt: no report of before the answer answers it
		identity["answers"] = state["answers"]
	return identity


class CommitTrailerEffect:
	"""The developer's round is done when its commit (after the base commit) carries the round's trailers."""

	def __init__(self, baseRef=None):
		self.baseRef = baseRef

	def find(self, state, role):
		identity = evidenceIdentity(state, role)
		base = git.baseCommit(state["cwd"], self.baseRef)
		return git.findRoundCommit(state["cwd"], identity, base)

	def reportFrom(self, record):
		"""The report a found commit stands for: a round commit only exists after a DONE developer report."""
		return {"STATUS": STATUS_DONE}


def evidencePath(evidenceDir, state, role, extra=None):
	"""<run>-<role>-<round>.json. A call with extra identity keys (a role called more than once in a round) gets a name that
	holds a digest of them, so its evidence never overwrites another call's."""
	name = f"{validateRunId(state['run'])}-{role}-{state.get('failed_rounds', 0)}"
	if extra:
		digest = hashlib.sha256(json.dumps(extra, sort_keys=True).encode("utf-8")).hexdigest()
		name += f"-{digest[:16]}"
	return os.path.join(evidenceDir, f"{name}.json")


def evidenceUpdate(path, identity):
	"""The recorded report; EvidenceRejected for every file that cannot be trusted."""
	try:
		with open(path, encoding="utf-8") as handle:
			data = json.load(handle)
	except (OSError, ValueError) as error:
		raise EvidenceRejected(f"{path}: unreadable: {error}") from error
	if not isinstance(data, dict):
		raise EvidenceRejected(f"{path}: not a JSON object")
	if data.get("schema") != config.driverValue("driver_evidence_schema"):
		raise EvidenceRejected(f"{path}: schema {data.get('schema')!r} is not the driver's evidence schema")
	for key, value in identity.items():
		if data.get(key) != value:
			raise EvidenceRejected(f"{path}: {key} {data.get(key)!r} is not {value!r}")
	report = data.get("report")
	if not isinstance(report, dict):
		raise EvidenceRejected(f"{path}: no report object")
	update = {"report": report}
	session = data.get("session")
	if isinstance(session, str) and session and report.get("STATUS") == "CHECKPOINT":
		update["sessions"] = {identity["role"]: session}
	return update


def readEvidence(path, identity):
	return evidenceUpdate(path, identity)["report"]


def loadEvidence(path, identity):
	"""The recorded report if trusted, else None (missing and untrusted are the same to the caller)."""
	try:
		return readEvidence(path, identity)
	except EvidenceRejected:
		return None


def syncDirectory(directory):
	descriptor = os.open(directory, os.O_RDONLY)
	try:
		os.fsync(descriptor)
	finally:
		os.close(descriptor)


def writeEvidence(path, report, identity, session=None):
	"""Write through a unique temporary file in the same directory: flushed and synced, then renamed into place."""
	directory = os.path.dirname(path)
	os.makedirs(directory, exist_ok=True)
	schema = config.driverValue("driver_evidence_schema")
	descriptor, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
	try:
		with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
			record = {"schema": schema, **identity, "report": report}
			if session and report.get("STATUS") == "CHECKPOINT":
				record["session"] = session
			json.dump(record, handle)
			handle.flush()
			os.fsync(handle.fileno())
		os.replace(temporary, path)
	except BaseException:
		with contextlib.suppress(OSError):
			os.unlink(temporary)
		raise
	syncDirectory(directory)


def lockPath(cwd):
	"""<common git dir>/<driver_lock_dir_name>/<sha256 of the worktree's full resolved path>.lock: outside the
	worktree, never committed. A hash of the path, not the name: two worktrees may share a basename."""
	_, commonDir = git.gitDirs(cwd)
	digest = hashlib.sha256(os.path.realpath(cwd).encode("utf-8")).hexdigest()
	return os.path.join(commonDir, config.driverValue("driver_lock_dir_name"), f"{digest}.lock")


@contextlib.contextmanager
def worktreeLock(cwd):
	"""An exclusive, non-blocking lock on the worktree's driver state: a second process gets RunLocked."""
	path = lockPath(cwd)
	os.makedirs(os.path.dirname(path), exist_ok=True)
	handle = open(path, "a+", encoding="utf-8")
	try:
		fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
	except BlockingIOError as error:
		handle.close()
		raise RunLocked(f"worktree {cwd} is locked by another process") from error
	try:
		yield
	finally:
		fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
		handle.close()


def sessionOf(state, role):
	"""The CLI session id the role's last run left in the state key sessions ("" when none)."""
	return (state.get("sessions") or {}).get(role, "")


def runAttempt(adapter, role, prompt, budgetUsd, state, resumeId):
	options = {"resumeSession": resumeId} if resumeId else {}
	if role in getattr(adapter, "roleRuntimes", {}):
		options["runId"] = state["run"]
	if isinstance(adapter, RoleRunner) and state.get("upgraded", {}).get(role):
		options["upgraded"] = True
	return adapter.runRole(role, prompt, budgetUsd, state["cwd"], **options)


def roleNode(role, adapter, evidenceDir, budgetUsd, promptOf, effect=None, identityOf=None, *, resumeCheckpoints=False):
	attempt = roleAttempt(role, adapter, evidenceDir, budgetUsd, promptOf, effect, identityOf)

	def run(state):
		update = attempt(state)
		if role == "flow-judge" or not (resumeCheckpoints or state.get("feature_flow")):
			return update
		for index in range(config.homeValue("budget", "flow_checkpoint_resumes_max")):
			if update.get("report", {}).get("STATUS") != "CHECKPOINT" or not update.get("sessions"):
				break
			view = {**state, "sessions": update["sessions"], "checkpoint_attempt": index + 1}
			update = attempt(view)
		return update
	return run


def roleAttempt(role, adapter, evidenceDir, budgetUsd, promptOf, effect=None, identityOf=None):
	"""identityOf: state -> the extra identity keys of this call, or None. The flow judge passes its decision kind and a digest
	of its material: the judge is called more than once in a round, and each call keeps its own evidence."""
	if role not in config.driverValue("driver_agent_roles"):
		raise ValueError(f"unknown agent role: {role}")

	def node(state):
		extra = identityOf(state) if identityOf is not None else {}
		if state.get("checkpoint_attempt"):
			extra = {**extra, "checkpoint_attempt": state["checkpoint_attempt"]}
		identity = {**evidenceIdentity(state, role), **extra}
		path = evidencePath(evidenceDir, state, role, extra)
		try:
			with worktreeLock(state["cwd"]):
				planError = planFingerprintError(state)
				if planError:
					return {"report": {}, "message": planError}
				with contextlib.suppress(EvidenceRejected):
					return evidenceUpdate(path, identity)
				if effect is not None:
					found = effect.find(state, role)
					if found is not None:
						report = effect.reportFrom(found)
						writeEvidence(path, report, identity)
						return {"report": report}
				return runCheckedRole(state, role, adapter, promptOf, budgetUsd, path, identity)
		except RunLocked:
			return {"report": {}, "message": config.driverValue("driver_worktree_lock_reason")}
		except GitError as error:
			return {"report": {}, "message": f"{config.driverValue('driver_git_error_reason')}: {error}"}

	return node


def shouldRetryFresh(resumeId, result, before, cwd):
	return bool(resumeId) and not result.ok and result.retryFresh and not git.pointerChanged(before, cwd)


def runCheckedRole(state, role, adapter, promptOf, budgetUsd, path, identity):
	before = git.pointerSnapshot(state["cwd"])
	prompt = promptOf(state)
	resumeId = sessionOf(state, role)
	result = runAttempt(adapter, role, prompt, budgetUsd, state, resumeId)
	planError = planFingerprintError(state)
	if planError:
		return {"report": {}, "message": planError}
	notice = ""
	if shouldRetryFresh(resumeId, result, before, state["cwd"]):
		notice = f"{config.driverValue('driver_resume_failed_reason')}: {result.message}"
		result = runAttempt(adapter, role, prompt, budgetUsd, state, "")  # once more, fresh
		planError = planFingerprintError(state)
		if planError:
			return {"report": {}, "message": planError}
	if git.pointerChanged(before, state["cwd"]):
		return {"report": {}, "message": config.driverValue("driver_git_pointer_reason")}
	if not result.ok:
		return {"report": {}, "message": result.message}  # no evidence: a later attempt may run again
	writeEvidence(path, result.header, identity, result.sessionId)
	update = {"report": result.header}
	if notice:
		update["message"] = notice
	if result.sessionId:  # a run that printed no id keeps the id the state already has
		update["sessions"] = {role: result.sessionId}
	return update


def commitNode(role, baseRef=None):
	"""The driver's commit of a role's round: skipped when the round's trailers are already on the branch.

	The changes are classified first: a secret-like or out-of-scope path, or no change at all, is a needs-decision
	and nothing is staged. The developer's PR description (driver_pr_description_file, at the worktree root) is left out
	of the classification: never staged, never a change of its own.
	"""
	if role not in config.driverValue("driver_agent_roles"):
		raise ValueError(f"unknown agent role: {role}")
	descriptionFile = config.driverValue("driver_pr_description_file")

	def node(state):
		identity = evidenceIdentity(state, role)
		cwd = state["cwd"]
		try:
			with worktreeLock(cwd):
				planError = planFingerprintError(state)
				if planError:
					return {"commit": "", "message": planError}
				base = git.baseCommit(cwd, baseRef)
				found = git.findRoundCommit(cwd, identity, base)
				if found is not None:
					return {"commit": found["sha"], "message": ""}
				try:
					changes = [change for change in git.changedFiles(cwd) if change["path"] != descriptionFile]
					verdict = git.classify(cwd, changes, baseRef)
				except GuardUnreadable as error:
					return {"commit": "", "message": f"{config.driverValue('driver_guard_reason')}: {error}"}
				if verdict["secret"]:
					return blocked("driver_secret_reason", verdict["secret"])
				if verdict["outOfScope"]:
					return blocked("driver_scope_reason", verdict["outOfScope"])
				if not verdict["safe"]:
					return {"commit": "", "message": config.driverValue("driver_empty_change_reason")}
				return {"commit": git.commitPaths(cwd, identity, verdict["safe"]), "message": ""}
		except RunLocked:
			return {"commit": "", "message": config.driverValue("driver_worktree_lock_reason")}
		except GitError as error:
			return {"commit": "", "message": f"{config.driverValue('driver_git_error_reason')}: {error}"}

	return node


def blocked(reasonKey, paths):
	return {"commit": "", "message": f"{config.driverValue(reasonKey)}: {', '.join(paths)}"}


def gateNode(gate, gateRunner):
	if gate not in config.driverValue("driver_gate_kinds"):
		raise ValueError(f"unknown gate: {gate}")
	if gate == "static-gate":
		raise ValueError("static-gate has its own node kind: staticGateNode runs the lint-gate own check")

	def node(state):
		passed, message = gateRunner(gate, state["cwd"])
		return {
			"gate": {"name": gate, "passed": bool(passed), "message": message},
			"message": "" if passed else message,  # a pass clears the message of an earlier failure
		}

	return node


def staticGateNode(scanner, factsFile=None):
	"""The static-gate node kind: scanner(cwd) runs the static gate (static_gate.scanStatic: own check plus native linters) and returns an
	object with status (pass, block or error) and message. The result handling is gateNode's: a failure carries its
	message back to the developer and a pass clears an earlier one. An error is a failed gate too; it never passes.
	When factsFile is given (the scanner was asked for the facts file too), a pass or a block puts the path in the state
	key static_facts; an error does not. Without factsFile the update is the same as before.
	The QA stage's scanner (static_gate.forTests) can defer findings to the developer: the gate then names their texts in
	deferred. A result with deferred findings alone has the status deferred, which is no pass.
	"""
	if "static-gate" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: static-gate")

	def node(state):
		result = scanner(state["cwd"])
		passed = result.status == "pass"
		update = {
			"gate": {"name": "static-gate", "passed": passed, "message": result.message},
			"message": "" if passed else result.message,
		}
		if getattr(result, "deferred", None):
			update["gate"]["deferred"] = list(result.deferred)
		if factsFile is not None and result.status in ("pass", "block", "deferred"):
			update["static_facts"] = factsFile
		return update

	return node


def securityGateNode(scanner):
	"""The security-gate node kind: scanner(cwd) returns an object with status (pass, block or error) and message.

	A block is a failed gate (the findings go back to the developer). An error (exit 2, a binary that cannot start,
	a changed-file list that cannot be read) is never a pass: the gate state carries status 'error' and the minor-fix
	graph stops at needs-decision with the message.
	"""
	if "security-gate" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: security-gate")

	def node(state):
		try:
			result = scanner(state["cwd"])
		except GitError as error:
			message = f"{config.driverValue('driver_git_error_reason')}: {error}"
			status = "error"
		else:
			status = result.status
			message = result.message
		passed = status == "pass"
		return {
			"gate": {"name": "security-gate", "passed": passed, "status": status, "message": message},
			"message": message if status == "block" else "",
		}

	return node


def redUpdate(status, message, passing=()):
	"""The gate state and the developer message of one red-check status: only a block goes back to qa. A pass keeps the passing
	cases too: they go on the list of green cases."""
	return {
		"gate": {"name": "red-check", "passed": status in ("pass", "skipped"), "status": status, "message": message},
		"message": message if status == "block" else "",
		"red_check_passing": list(passing) if status in ("block", "pass") else [],
	}


def redCheckNode(scanner, baseRef=None):
	"""The red-check node kind: scanner(cwd, base, files, cases) returns an object with status (pass, block, skipped or error),
	message and passing, as red_check.scanRed does with the language bound in. base is the topic's base commit (git.baseCommit
	with baseRef, default the worktree's recorded target), the same base the other nodes use.

	Reads the state keys cwd, red_check_files (the topic's test files, relative to cwd) and red_check_cases (the node ids to judge;
	a reviewer's gap tests are left out). Writes gate, message (a block only) and red_check_passing (the cases that pass on the
	base). A base that cannot be read is an error: never a pass.
	A fix whose cases all pass on the base is a block. A feature (state feature_flow) goes on with them: a refactoring has no
	red case, and each one still needs a mutant that turns it red (green_proof.py).
	"""
	if "red-check" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: red-check")

	def node(state):
		try:
			base = git.baseCommit(state["cwd"], baseRef)
		except GitError as error:
			return redUpdate("error", f"{config.driverValue('driver_git_error_reason')}: {error}")
		result = scanner(state["cwd"], base, list(state.get("red_check_files") or []),
			list(state.get("red_check_cases") or []))
		if result.status == red_check.BLOCK and result.passing and state.get("feature_flow"):
			return redUpdate(red_check.PASS, red_check.passText(0, result.passing), result.passing)
		return redUpdate(result.status, result.message, result.passing)

	return node


def onlyPrDescription(cwd, status):
	"""Match the entire NUL-delimited status so staged, tracked and additional paths stay dirty."""
	name = config.driverValue("driver_pr_description_file")
	if os.path.basename(name) != name or status != f"?? {name}\0":
		return False
	return stat.S_ISREG(os.lstat(os.path.join(cwd, name)).st_mode)


def checkedHeadOf(cwd, testsPassed, runner):
	"""Only an untracked PR draft at the root may accompany the tested HEAD."""
	if testsPassed is not True:
		return None
	try:
		status = runner(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all")
		if status and not onlyPrDescription(cwd, status):
			return None
		return runner(cwd, "rev-parse", "HEAD").strip() or None
	except (GitError, OSError):
		return None


def olderBuild(result):
	"""The key of a gate whose tests ran with a build that is older than the topic's change of these files; {} without one."""
	files = list(getattr(result, "olderSources", ()))
	return {"older_build_sources": files} if files else {}


def coverageGateNode(scanner, runner=git.git):
	"""The coverage-gate node kind: scanner(cwd) returns an object with status (pass, block, skipped or error), message
	and reportPath (the report file on pass, else None), as coverage_gate.scanChanges does.

	A pass carries the report path in the state key coverage_report. A skip passes with no report (coverage_report None)
	and no developer message: a later node sees there is no report and skips too. A block is a failed gate: the findings
	go back to the developer. An error is never a pass: the gate state carries status 'error' and no developer message,
	and the graph stops at needs-decision.
	A pass also carries the coverage command's timing: coverage_seconds (its wall-clock seconds) and coverage_workers (its
	worker count), both None when the binary gave none. Every other status sets both to None.
	A pass also carries coverage_missing (the requested paths the coverage report left out, [] when none) and
	coverage_derives_targets (whether the command's targets come from the changed files, None when the binary gave none).
	Every other status sets coverage_missing to [] and coverage_derives_targets to None.
	coverage_command_hint is the coverage command's hint for the crap gate's rule 5 message (the scanner's commandHint, "" when
	the scanner gives none), whatever the status.
	The tests: tests_passed is True when the command ran the tests and they passed (pass, measured or not), False when they
	failed (block), and None (unset) on a skip or an error, so the merge route refuses for lack of evidence. coverage_measured
	is the scanner's measured flag on pass and block (the tests ran), None otherwise. coverage_reason is the scanner's message
	whatever the status: the crap and mutation gates write it into their skip message when there is no report.
	checked_head is recomputed by checkedHeadOf on every status, so an earlier pass never survives a failed run.
	runner(cwd, *args) runs git (default git.git).
	"""
	if "coverage-gate" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: coverage-gate")

	def node(state):
		result = seconds = workers = derives = measured = testsPassed = None
		missing = []
		hint = ""
		try:
			result = scanner(state["cwd"])
			status, message, report = result.status, result.message, result.reportPath
			hint = getattr(result, "commandHint", "")
			if status in ("pass", "block"):
				testsPassed = status == "pass"
				measured = getattr(result, "measured", None)
			if status == "pass":
				seconds, workers = result.seconds, result.workers
				missing, derives = list(result.missing), result.derivesTargets
		except GitError as error:
			status, message, report = "error", f"{config.driverValue('driver_git_error_reason')}: {error}", None
		return {
			"gate": {"name": "coverage-gate", "passed": status in ("pass", "skipped"), "status": status,
				"message": message, **olderBuild(result)},
			"message": message if status == "block" else "",
			"coverage_report": report if status == "pass" else None,
			"coverage_seconds": seconds,
			"coverage_workers": workers,
			"coverage_missing": missing,
			"coverage_derives_targets": derives,
			"coverage_command_hint": hint,
			"tests_passed": testsPassed,
			"checked_head": checkedHeadOf(state["cwd"], testsPassed, runner),
			"coverage_measured": measured,
			"coverage_reason": message,
		}

	return node


def coverageReason(state):
	"""Why the coverage gate left no report: the state key coverage_reason (the scanner's message, which for a language with
	no coverage tool is the tests-only reason), else the coverage gate's gate message (a state from before that key)."""
	reason = state.get("coverage_reason")
	if reason is None:
		reason = (state.get("gate") or {}).get("message", "")
	return reason


def crapUpdate(status, message):
	"""The gate state of one crap-gate status. A block is recorded, never sent to the developer: its text is crap_report, which the
	code reviewer and the flow judge read. The developer message stays empty."""
	return {
		"gate": {"name": "crap-gate", "passed": status in ("pass", "skipped"), "status": status, "message": message},
		"message": "",
		"crap_report": message if status == "block" else "",
	}


def crapGateNode(judge):
	"""The crap-gate node kind: judge(factsPath, coveragePath, missing, derivesTargets, commandHint) returns an object with
	status (pass, block or error), message and note, as crap_gate.judgeCrap does with the limits bound in.

	Reads the state keys static_facts (the static gate's facts file), coverage_report (the coverage gate's report),
	coverage_missing (the paths the report left out; absent in an older state means none), coverage_derives_targets
	(absent or None means false) and coverage_command_hint (absent means "").
	No report: the step is skipped and passes, with the coverage gate's reason and no developer message; but when the
	coverage gate failed, it is an error. A block is a failed gate (the findings go back to the developer). An error (a
	missing facts file, or an input that cannot be read) is never a pass and never a skip.
	"""
	if "crap-gate" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: crap-gate")

	def node(state):
		coverage = state.get("coverage_report")
		if coverage is None:
			gate = state.get("gate") or {}
			if gate.get("name") != "coverage-gate":
				return crapUpdate("skipped", "crap-gate: skipped: no coverage report (no coverage-gate result in the state)")
			if gate.get("status") == "error":
				return crapUpdate("error", f"crap-gate: the coverage gate failed: {gate.get('message', '')}")
			return crapUpdate("skipped", f"crap-gate: skipped: no coverage report ({coverageReason(state)})")
		facts = state.get("static_facts")
		if facts is None:
			return crapUpdate("error", "crap-gate: no facts file from the static gate")
		result = judge(facts, coverage, state.get("coverage_missing") or [], bool(state.get("coverage_derives_targets")),
			state.get("coverage_command_hint") or "")
		text = result.note if result.status == "pass" else result.message
		return crapUpdate(result.status, text)

	return node


def sessionUpdate(update):
	"""The CLI session a role run kept (the roleNode update's sessions key), for a factory wrapper to pass on: without it the
	next run of the role is a fresh call, not the resume of the session the CHECKPOINT printed."""
	return {"sessions": update["sessions"]} if update.get("sessions") else {}


def personDecisionOf(text, state):
	"""text with the person's answer to the stop of this step appended (state person_decision), or text as it is when no answer
	is waiting for a role. A role's prompt builder calls it; the node that ran the role clears person_decision."""
	decision = state.get("person_decision")
	if not decision:
		return text
	return f"{text}\n{config.driverValue('driver_person_decision_text').format(decision=decision)}"


def validAnswer(request, choices, refusedRequest, accepts=None):
	"""The person's answer to request, asked again (refusedRequest(why)) until it is one of choices; () takes any answer.
	accepts(answer): whether an answer that is no text is one for this stop; any other of that form is refused.
	The loop is inside the node on purpose: LangGraph replays the earlier answers when the node runs again, so a refused
	answer changes no state, and a checkpoint that waits from before the choices is asked by the same rule."""
	while True:
		answer = interrupt(request)
		if accepts is not None and isinstance(answer, dict):
			if accepts(answer):
				return answer
			refused = config.driverValue("driver_decision_not_for_this_stop_text")
		else:
			refused = decisions.refusalOf(answer, choices)
		if not refused:
			return answer
		request = refusedRequest(refused)


def gateWarnings(state, gate):
	"""The state's gate_warnings after one more run of gate: the text of a skip, or of a pass that left something unchecked,
	replaces the gate's earlier one; a run without such a text removes it. The pass of a gate of driver_gate_skip_warning_names
	leaves nothing unchecked: its text is no warning."""
	warnings = dict(state.get("gate_warnings") or {})
	name, message = gate.get("name"), gate.get("message")
	if name in config.driverValue("driver_gate_warning_names"):
		warnings.pop(name, None)
		telling = ("skipped",) if name in config.driverValue("driver_gate_skip_warning_names") else ("pass", "skipped")
		if gate.get("status") in telling and message:
			warnings[name] = message
	return warnings


def interruptNode(kind, describe=None, acceptsOf=None):
	"""The wait for the person. describe(state): (choices, answer lines) of the stop (decisions.py); with it the node takes
	only one of the choices when there are any, and the interrupt carries both for the status. acceptsOf(state): the check of
	an answer that is no text (validAnswer)."""
	if kind not in config.driverValue("driver_interrupt_kinds"):
		raise ValueError(f"unknown interrupt kind: {kind}")

	def node(state):
		request = {"kind": kind, "run": state.get("run"), "message": state.get("message", "")}
		if describe is None:
			return {"outcome": kind, "decision": interrupt(request)}
		choices, lines = describe(state)
		request = {**request, "choices": list(choices), "answers": lines}
		return {"outcome": kind, "decision": validAnswer(request, choices,
			lambda refused: {**request, "message": f"{refused}\n{request['message']}"}, acceptsOf(state) if acceptsOf else None)}

	return node


def scriptCommitNode(runner=git.git, node="", kind=None):
	"""The commit node kind (commit_node.py): stages the change's explicit paths and commits them once the gates passed.
	runner(cwd, *args, stdin=None) runs git; the default is git.git. node: the graph's name for this commit node (commit_qa,
	commit_round), forwarded to commit_node.makeCommitNode so the commit's identity trailers name it."""
	return planGuard(commit_node.makeCommitNode(runner, node, kind), "commit_status", commit_node.ERROR)


def scriptMergeOriginNode(runner=git.git):
	"""The merge-origin node kind (merge_origin_node.py): merges the topic's recorded target branch into the worktree's
	branch. runner(cwd, *args, stdin=None) runs git; the default is git.git."""
	return merge_origin_node.makeMergeOriginNode(runner)


def mutationUpdate(status, message, survivors=(), results=(), older=None):
	"""The gate state and the mutation results of one mutation status. A block is recorded, never sent to the developer: the
	survivors (mutation_survivors) and every judged mutant (mutation_results, caught and survived) go on to the code reviewer
	and the flow judge. Only a pass or a block keeps its results; the developer message stays empty."""
	kept = status in ("pass", "block")
	return {
		"gate": {"name": "mutation", "passed": status in ("pass", "skipped"), "status": status, "message": message, **(older or {})},
		"message": "",
		"mutation_survivors": list(survivors) if status == "block" else [],
		"mutation_results": list(results) if kept else [],
	}


def mutationGateNode(scanner):
	"""The mutation-gate node kind: scanner(cwd, factsFile, coverageFile, seconds, workers) returns an object with status
	(pass, block, skipped or error), message and survivors, as mutation_gate.scanChanges does with the language bound in.

	Reads the state keys static_facts (the static gate's facts file), coverage_report (the coverage gate's report),
	coverage_seconds and coverage_workers (the coverage run's timing: the run's --seconds and --workers).
	No coverage report (the coverage gate was skipped, or has no result): a skip with the coverage gate's reason and no
	developer message. A block is recorded, never a developer message: the survivors are kept in mutation_survivors and the flow judge routes them.
	An error is never a pass: no developer message, so the graph stops at needs-decision. A pass or a skip keeps
	mutation_survivors empty.
	"""
	if "mutation" not in config.driverValue("driver_gate_kinds"):
		raise ValueError("unknown gate: mutation")

	def node(state):
		coverage = state.get("coverage_report")
		if coverage is None:
			gate = state.get("gate") or {}
			reason = coverageReason(state) if gate.get("name") == "coverage-gate" else "no coverage-gate result in the state"
			return mutationUpdate("skipped", config.driverValue("driver_mutation_skip_no_report_text").format(reason=reason))
		facts = state.get("static_facts")
		if facts is None:
			return mutationUpdate("error", config.driverValue("driver_mutation_no_facts_text"))
		seconds, workers = state.get("coverage_seconds"), state.get("coverage_workers")
		if seconds is None or workers is None:
			return mutationUpdate("error", config.driverValue("driver_mutation_no_timing_text"))
		result = scanner(state["cwd"], facts, coverage, seconds, workers)
		return mutationUpdate(result.status, result.message, result.survivors, result.results, olderBuild(result))

	return node


def reviewMutationUpdate(status, message, survivors=(), older=None):
	"""The review-mutant result: only the review_mutation key, so the automatic scan's gate and survivors are never touched."""
	return {"review_mutation": {"status": status, "message": message, "survivors": list(survivors), **(older or {})}}


REVIEW_SEVERITY = {"skipped": 0, "pass": 1, "block": 2, "error": 3}


def withGreenProof(ordinary, proof):
	"""The review-mutant result of the reviewer's own mutants with the proof of the green cases (green_proof.ProofResult) added: the
	worse status with the text of whoever has it, the survivors of both, and every green case with how it ended (green)."""
	worst = max(ordinary["status"], proof.status, key=REVIEW_SEVERITY.get)
	texts = [text for status, text in ((ordinary["status"], ordinary["message"]), (proof.status, proof.message)) if status == worst and text]
	return {"review_mutation": {**ordinary, "status": worst, "message": "\n".join(texts),
		"survivors": [*ordinary["survivors"], *proof.survivors], "green": list(proof.cases)}}


def reviewMutantGateNode(mutantScanner=None, greenScanner=None):
	"""The review-mutant gate node kind: runs only the code reviewer's mutants (state review_mutants) through
	mutantScanner(cwd, mutants, seconds, workers), as mutation_gate.scanMutants does with the language bound in. It does not
	replace the automatic scan: its result is state review_mutation (status, message, survivors) and nothing else.

	No mutants (review_mutants empty or missing): a skipped result with its own text. No mutantScanner, or no coverage timing
	(coverage_seconds and coverage_workers): an error. Any problem the scanner reports stays an error, never dropped.

	The mutants for green cases are a second job that changes nothing in the first: greenScanner(cwd, cases, mutants) runs the
	state's review_green_mutants for its green_cases (green_proof.prove), and withGreenProof joins the two results. It needs no
	coverage. After an error of the first job it does not run: the answer to that stop runs both.
	"""

	def ordinary(state):
		mutants = state.get("review_mutants") or []
		if not mutants:
			return reviewMutationUpdate("skipped", config.driverValue("driver_review_mutants_none_text"))
		if mutantScanner is None:
			return reviewMutationUpdate("error", config.driverValue("driver_mutants_no_scanner_text"))
		seconds, workers = state.get("coverage_seconds"), state.get("coverage_workers")
		if seconds is None or workers is None:
			return reviewMutationUpdate("error", config.driverValue("driver_mutation_no_timing_text"))
		result = mutantScanner(state["cwd"], mutants, seconds, workers)
		return reviewMutationUpdate(result.status, result.message, result.survivors, olderBuild(result))

	def node(state):
		update = ordinary(state)
		cases = state.get("green_cases")
		if not cases or update["review_mutation"]["status"] == "error":
			return update
		return withGreenProof(update["review_mutation"], greenScanner(state["cwd"], cases, state.get("review_green_mutants") or []))

	return node


def roleSnapshotNode(runner=git.git):
	"""The role-guard snapshot node kind (role_guard.py): runs before a role's LLM node and stores the checkout's state in
	role_snapshot. runner(cwd, *args, stdin=None) runs git; the default is git.git."""
	return role_guard.makeSnapshotNode(runner)


def roleCompareNode(role, runner=git.git):
	"""The role-guard compare node kind (role_guard.py) for one role: runs after the role's LLM node and sets
	role_guard_outcome (clean, notice, alert or error) with the message and the reminders. runner as above."""
	return role_guard.makeCompareNode(role, runner)
