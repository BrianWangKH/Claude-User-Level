"""The commit gate's reuse of a coverage result for an identical state (hooks/gates/coverage_gate.py is the only caller).

A fingerprint identifies the state under check: the base commit, the diff of the working tree against it, the untracked
files (sandbox placeholders left out: 0 bytes and no write bit), and the bytes of the home config. A passed result is
reused for the same fingerprint without limit. A result that did not pass (a red suite, block) is reused only while it
is younger than the limit failed_result_reuse_seconds, and its message says so. An error is never stored, so it is
never reused. Anything unsure (no fingerprint, a record that cannot be read, a record dated after now) runs the gate again:
a reused record is never read as a pass unless it recorded one.

Reads: .hook-only/gates/ (the records); the repo through git. Writes: the records, through statefile.writeJson.
Output: fingerprint(...) returns the text or None; reusable(...) returns the stored result or None; store(...) writes.
Fails: never raises into the gate; a record that cannot be written is left unwritten (the gate runs again next time).
Kind: rule - the reuse decision only; the gate's own judgement is in the driver.
"""
import hashlib
import json
import os
import stat
import subprocess
from datetime import datetime

import clock
import hookonly
import statefile

SCHEMA = 1  # the "schema" of the records (statefile.writeJson needs an int one, RULES.md S7)
PASS = "pass"
BLOCK = "block"
RESULT_PREFIX, FAILED_PREFIX = "result-", "failed-"
PLACEHOLDER_MODE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def fingerprint(root, base, configFile, localFile=None):
	"""The fingerprint of the state under check, or None when any part of it cannot be read (the caller runs the gate).
	configFile (home.json) must be readable; localFile (the machine's local.json override) may be absent, which is a
	fixed value of its own."""
	try:
		digest = hashlib.sha256(base.encode())
		digest.update(subprocess.run(["git", "-C", root, "diff", "--binary", base, "--"], capture_output=True,
			check=True).stdout)
		listing = subprocess.run(["git", "-C", root, "ls-files", "--others", "--exclude-standard", "-z"],
			capture_output=True, check=True).stdout.decode("utf-8", "surrogateescape")
		for path in sorted(name for name in listing.split("\0") if name):
			full = os.path.join(root, path)
			if hookonly.isHookOnlyPath(path) or isPlaceholder(full):  # the gates' own files are not the state under check
				continue
			with open(full, "rb") as handle:
				body = handle.read()
			digest.update(path.encode("utf-8", "surrogateescape"))
			digest.update(hashlib.sha256(body).digest())
		with open(configFile, "rb") as handle:
			digest.update(handle.read())
		if localFile is not None and os.path.exists(localFile):
			with open(localFile, "rb") as handle:
				digest.update(handle.read())
		else:
			digest.update(b"no local file")
	except (OSError, subprocess.CalledProcessError):
		return None
	return digest.hexdigest()[:20]


def isPlaceholder(path):
	"""A sandbox placeholder: an empty file with no write bit (the sandbox puts them at protected names)."""
	try:
		info = os.lstat(path)
	except OSError:
		return False
	return stat.S_ISREG(info.st_mode) and info.st_size == 0 and not info.st_mode & PLACEHOLDER_MODE_BITS


def recordPath(work, prefix, fp):
	return os.path.join(work, f"{prefix}{fp}.json")


def readRecord(path):
	"""The record as a dict, or None when there is none or it cannot be read as one."""
	try:
		with open(path, encoding="utf-8") as handle:
			record = json.load(handle)
	except (OSError, ValueError):
		return None
	return record if isinstance(record, dict) else None


def clockTime(moment):
	"""An epoch moment as local time with its UTC offset (clock.isoOf), for a message."""
	return clock.isoOf(datetime.fromtimestamp(moment).astimezone())


def complete(record):
	"""Whether a record holds what the gate reuses: a message, the state the CRAP step reads, and the merged report."""
	return isinstance(record.get("message"), str) and isinstance(record.get("state"), dict) and isinstance(record.get("report"), dict)


def reusable(work, fp, now, reuseSeconds):
	"""The stored result for fp when it may stand in for a new run, as a dict {status, message, state, report}, else None.
	A pass is reused as it is. A failure (BLOCK) is reused only when measured less than reuseSeconds before now (0: never),
	and its message gets a last line saying when it was measured and until when it is reused. A record that does not hold
	all of that is not reused."""
	if fp is None:
		return None
	record = readRecord(recordPath(work, RESULT_PREFIX, fp))
	if record is not None and record.get("status") == PASS and complete(record):
		return record
	record = readRecord(recordPath(work, FAILED_PREFIX, fp))
	if record is None or record.get("status") != BLOCK or not complete(record):
		return None
	measuredAt = record.get("at")
	if isinstance(measuredAt, bool) or not isinstance(measuredAt, (int, float)):
		return None
	if not 0 <= now - measuredAt < reuseSeconds:
		return None
	note = (f"(measured at {clockTime(measuredAt)} and not run again: a result that didn't pass is reused until "
		f"{clockTime(measuredAt + reuseSeconds)}, quality limit failed_result_reuse_seconds)")
	return {**record, "message": f"{record.get('message', '')}\n{note}".strip()}


def store(work, fp, result, now):
	"""Records a result of the gate: a pass per fingerprint, a block as the newest failure of the fingerprint. Errors and
	skips are not recorded (they are run again). A record that cannot be written is left out, never an error."""
	if result["status"] == PASS:
		prefix, record = RESULT_PREFIX, {"status": PASS}
	elif result["status"] == BLOCK:
		prefix, record = FAILED_PREFIX, {"status": BLOCK, "at": now}
	else:
		return
	record.update({"schema": SCHEMA, "message": result.get("message", ""), "state": result["state"],
		"report": result.get("report", {})})
	try:
		os.makedirs(work, exist_ok=True)
		statefile.writeJson(recordPath(work, prefix, fp), record)
	except (OSError, ValueError, TypeError):
		pass
