"""The verify gate of the driver: the topic's real-data checks (plans/verify/<topic>.json), run by the script layer.

The driver runs hooks/gates/verify.py as a subprocess using driver_verify_command, as every gate program
(adapter.runGateProcess): in its own session, which a stop of the run ends, and with no time limit of its own. Each check
has its limit (verify_check_timeout_seconds or the spec's timeout_seconds), so a total would only fail a spec whose checks
all kept to theirs. The script writes its result to <worktree>/<driver_verify_result_path>; this module reads that file and
maps it to a gate status: pass, block (a check failed; the names and reasons go to the message), error (the
script could not run, its result is unreadable or contradicts itself), or skipped (the topic has no real-data spec:
verify_planned is False, so nothing runs). An error is never a pass.

A topic with a spec is a block-or-pass gate, and its outcome goes to merge_checks (verify_outcome). Whether an agent
verifier judges the same topic is the verifier node's business, not this gate's.
"""

import json
import os
import pathlib

from driver import adapter, config

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"
GATE = "verify"


class VerifyScanError(Exception):
	"""The verify script could not run, or its result is missing or unreadable (never a pass)."""


def statusOf(result):
	"""(status, message) of a verify result (the script's JSON object, or None when there is no spec). The script writes error only
	when it could not judge, and otherwise at least one check, each with ok true or false: any other shape is an error."""
	if result is None:
		return SKIPPED, ""
	if not isinstance(result, dict):
		return ERROR, "verify result is not an object"
	if "error" in result:
		return ERROR, str(result["error"] or "verify result has an error with no text")
	checks = result.get("checks")
	if not isinstance(checks, list):
		return ERROR, "verify result has no checks list"
	if not checks:
		return ERROR, "verify result lists no check"
	if not all(isinstance(check, dict) and isinstance(check.get("ok"), bool) for check in checks):
		return ERROR, "verify result has a check without ok true or false"
	failed = [check for check in checks if not check["ok"]]
	passed = result.get("passed")
	if passed is True and not failed:
		return PASS, ""
	if passed is False and failed:
		return BLOCK, "\n".join(f"{check.get('name', '?')}: {check.get('why', '')}" for check in failed)
	return ERROR, "verify result contradicts itself (passed flag and failing checks disagree, or no passed flag)"


def templateOf():
	"""The configured verify command with its script path expanded (a leading ~); its placeholders are still unfilled."""
	configured = config.driverValue("driver_verify_command")
	return [configured[0], os.path.expanduser(configured[1])] + configured[2:]


def fillOf(template, cwd, topic, run):
	return [part.format(cwd=cwd, topic=topic, run=run) for part in template]


def commandOf(cwd, topic, run):
	return fillOf(templateOf(), cwd, topic, run)


def resultPathOf(cwd, run):
	return os.path.join(cwd, config.driverValue("driver_verify_result_path").format(run=run))


def scanVerify(cwd, topic, run, mainDir, command=None):
	"""Runs the verify script for the worktree cwd and returns its result object. Raises VerifyScanError when the script
	cannot run, exits nonzero, writes no result or writes an unreadable one. The script reads the main checkout from
	WT_MAIN_DIR. A run verifies more than once under one result path, so an earlier result is removed first: the script exits 0
	without writing when the spec is gone, and the old pass must not answer for this content."""
	argv = commandOf(cwd, topic, run) if command is None else fillOf(command, cwd, topic, run)
	path = resultPathOf(cwd, run)
	try:
		pathlib.Path(path).unlink(missing_ok=True)
	except OSError as error:
		raise VerifyScanError(f"the earlier verify result at {path} cannot be removed: {error}") from error
	try:
		done = adapter.runGateProcess(argv, cwd, env={"WT_MAIN_DIR": str(mainDir)})
	except OSError as error:
		raise VerifyScanError(f"verify script cannot run: {error}") from error
	if done.returncode != 0:
		detail = done.stderr.strip() or done.stdout.strip() or "no output"
		raise VerifyScanError(f"verify script exited {done.returncode}: {detail}")
	if not os.path.isfile(path):
		raise VerifyScanError(f"verify script wrote no result at {path}")
	try:
		with open(path, encoding="utf-8") as handle:
			return json.load(handle)
	except (OSError, ValueError) as error:
		raise VerifyScanError(f"verify result at {path} is not readable: {error}") from error


def verifyGateNode(scan):
	"""The verify gate node. scan(state) returns the verify result (or raises VerifyScanError). A topic with no real-data spec
	(verify_planned False) is skipped without scanning. The update: gate (name, status, message), message (why it failed, for
	the stop the person reads; "" on a pass) and verify_outcome, the status (merge_checks reads it: pass passes the real-data
	check)."""
	def node(state):
		if not state.get("verify_planned"):
			return {"gate": {"name": GATE, "status": SKIPPED, "message": ""}, "verify_outcome": SKIPPED}
		try:
			status, message = statusOf(scan(state))
		except (VerifyScanError, OSError, ValueError) as error:
			status, message = ERROR, f"verify: {error}"
		return {"gate": {"name": GATE, "status": status, "message": message}, "verify_outcome": status, "message": message}

	return node
