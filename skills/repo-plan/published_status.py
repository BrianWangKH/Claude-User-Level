"""The published run status, read for run-result.py and worker-status.py (the planning session's sandboxed readers).

The hooks publish every run's status to <main>/.hook-only/status/<topic>.<run>.json (schema 1) and the pointer
<topic>.current.json ({"schema": 1, "run": n}) whenever a run record is written, on every heartbeat, in the
reconciler and when auto-finish archives a run (hooks/lib/runstate.py publishStatus). This module only reads them:
stdlib plus config/homeconfig, never anything under hooks/ (that tree is closed to a sandboxed session, and a repo
must not see the home's hooks; a test, not included in the public version, enforces it). PHASES, ACTIVE and WAIT_ENDS are the home's
scripts/run_phases.py, which runstate imports too; a test (not included in the public version) checks the published values against them.

read() gives one view: the status file's agent text with its PHASE line replaced by the phase as seen now (a run
whose last sign of life is older than heartbeat_interval_seconds x orphan_missed_beats_count reads as a suspected
orphan, the rule runstate applies at its own read), or, when the file can't be used, `PHASE: unknown` and the file
and why. Fails: loud and never a traceback: a missing, unreadable or invalid file is the unknown view.
"""

import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "config"))  # homeconfig
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), "scripts"))  # run_phases
import homeconfig  # noqa: E402
from run_phases import ACTIVE, PHASES, WAIT_ENDS  # noqa: E402,F401  (the hooks' own: runstate imports the same)

SCHEMA = 1
SETTINGS_ERRORS = (homeconfig.ConfigError, KeyError, ValueError, TypeError)
ARCHIVED = "archived legacy run: no published status"


class View:
	"""What read() found: doc (the published status, None when unusable), phase as seen now, text to print."""

	def __init__(self, doc, phase, text):
		self.doc, self.phase, self.text = doc, phase, text


def isCount(value):
	return type(value) is int


def loadJson(path):
	"""(object, None) or (None, why): why is `missing` or the parse error."""
	try:
		with open(path, encoding="utf-8") as f:
			return json.load(f), None
	except FileNotFoundError:
		return None, "missing"
	except (OSError, ValueError) as error:
		return None, str(error)


def pointerRun(path):
	"""(run, None) or (None, why) from the pointer file."""
	data, why = loadJson(path)
	if why:
		return None, why
	if not isinstance(data, dict) or data.get("schema") != SCHEMA or type(data.get("schema")) is not int:
		return None, f"schema {data.get('schema') if isinstance(data, dict) else data!r} is not {SCHEMA}"
	if not isCount(data.get("run")):
		return None, "run missing or invalid"
	return data["run"], None


def checks(topic, run):
	"""field -> test of a run file's values."""
	text = lambda v: isinstance(v, str)  # noqa: E731
	maybeDict = lambda v: v is None or isinstance(v, dict)  # noqa: E731
	return {
		"topic": lambda v: v == topic,
		"run": lambda v: isCount(v) and v == run,
		"phase": lambda v: v in PHASES,
		"agent": text,
		"detail": lambda v: isinstance(v, dict),
		"detail_text": text,
		"claude": maybeDict,
		"outcome": maybeDict,
		"runs_dir": text,
		"archived": lambda v: isinstance(v, bool),
		"last_beat_at": lambda v: v is None or text(v),
		"published_at": text,
	}


def invalidField(doc, topic, run):
	"""Why doc isn't a schema-1 status of topic's run, else None."""
	if not isinstance(doc, dict):
		return "not an object"
	if doc.get("schema") != SCHEMA or type(doc.get("schema")) is not int:
		return f"schema {doc.get('schema')!r} is not {SCHEMA}"
	for field, ok in checks(topic, run).items():
		if field not in doc or not ok(doc[field]):
			return f"{field} missing or invalid"
	return None


def missingWhy(mainDir, topic):
	"""Why no file: an archive without a published status says so, else just missing."""
	archive = homeconfig.archivePath(mainDir, topic)
	return ARCHIVED if os.path.isdir(archive) else "missing"


def load(mainDir, topic, run):
	"""(doc, None) or (None, (path, why)) for run (None: the pointer's run). No file is opened for a topic holding
	"." (published ids are <topic>.<run>)."""
	if "." in topic:
		return None, (homeconfig.statusCurrentPath(mainDir, topic), f"topic {topic} contains '.'")
	if run is None:
		pointer = homeconfig.statusCurrentPath(mainDir, topic)
		run, why = pointerRun(pointer)
		if why:
			return None, (pointer, missingWhy(mainDir, topic) if why == "missing" else why)
	path = homeconfig.statusPath(mainDir, topic, run)
	doc, why = loadJson(path)
	if why:
		return None, (path, missingWhy(mainDir, topic) if why == "missing" else why)
	why = invalidField(doc, topic, run)
	return (None, (path, why)) if why else (doc, None)


def number(key):
	"""budget run_state key as a number; ValueError when local.json holds an invalid value for it (homeconfig would
	quietly use home.json's, and a wrong limit must not pass for the right one) or it isn't a number."""
	for problem in homeconfig.problems():
		if problem["key"] == f"budget.run_state.{key}":
			raise ValueError(f"{key}: local.json value is invalid ({problem['why']})")
	value = homeconfig.get("budget", f"run_state.{key}")
	if isinstance(value, bool) or not isinstance(value, (int, float)):
		raise ValueError(f"{key} must be a number, got {value!r}")
	return value


def pollSeconds():
	"""status_wait_poll_seconds (budget run_state)."""
	return number("status_wait_poll_seconds")


def ageSeconds(stamp, now):
	"""Whole seconds from the ISO stamp (with a UTC offset) to now; None when it isn't one."""
	try:
		then = datetime.fromisoformat(stamp)
	except (TypeError, ValueError):
		return None
	return int((now - then).total_seconds()) if then.tzinfo else None


def staleReason(doc, now):
	"""The suspected-orphan line when an active run's last sign of life is too old (> heartbeat_interval_seconds x
	orphan_missed_beats_count, or unknown), else None. ValueError and friends when the settings can't be used."""
	if doc["phase"] not in ACTIVE:
		return None
	limit = number("heartbeat_interval_seconds") * number("orphan_missed_beats_count")
	age = ageSeconds(doc["last_beat_at"], now)
	if age is not None and age <= limit:
		return None
	seen = f"{doc['last_beat_at']} is {age} s old" if age is not None else f"{doc['last_beat_at']!r} is not a time"
	return f"stale: last sign of life {seen}, limit {limit:g} s (heartbeat_interval_seconds x orphan_missed_beats_count)"


def agentText(doc, stale):
	"""The published agent text with its PHASE line as seen now (orphan, suspected, when stale)."""
	if not stale:
		return doc["agent"]
	lines = doc["agent"].split("\n")
	seen = ["PHASE: orphan", f"ORPHAN-OF: {doc['phase']}", "CONFIDENCE: suspected", stale]
	at = next((i for i, line in enumerate(lines) if line.split(" ", 1)[0] == "PHASE:"), 0)
	return "\n".join(lines[:at] + seen + lines[at + 1:])


def unknownView(path, why):
	return View(None, "unknown", f"PHASE: unknown\nstatus file: {path}: {why}")


def read(mainDir, topic, run, now):
	"""One View of topic's run (run None: the current one) as of now (an aware datetime)."""
	doc, problem = load(mainDir, topic, run)
	if problem:
		return unknownView(*problem)
	try:
		stale = staleReason(doc, now)
	except SETTINGS_ERRORS as error:
		return unknownView(homeconfig.statusPath(mainDir, topic, doc["run"]), error.args[0] if error.args else error)
	return View(doc, "orphan" if stale else doc["phase"], agentText(doc, stale))
