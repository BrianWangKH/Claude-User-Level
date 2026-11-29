"""Merge-slow baseline from history: how long the merge step took in this repository's
earlier runs, used only to tell a merge as slow (run-steps.py; the merge is never ended). A step's own time limit,
the only one that ends it, is its step_limit_default_seconds (defaultLimit): each step's program enforces its own
timeouts, so the runner's limit is a lenient backstop that history must not shorten.

limitOf(samples, name, limits) is the rule (pure): the newest step_limit_history_count samples (seconds, newest
first by end time); with fewer than step_limit_min_samples_count of them, the step's default
(step_limit_default_seconds); otherwise their median x step_limit_factor. No floor: only the sample count guards a
short value. All in budget run_state (home.json; config/local.json may override them).
Samples (stepSamples): the last attempt of each run's step that ended done (and, for a step listed in
step_limit_sample_outcomes, with an outcome in its list: a refused merge is not a merge), ended_at minus started_at,
from the run records of every linked worktree of the main checkout (`git worktree list`) and of every archived topic
(<main>/.hook-only/archive/<topic>/, a real directory; a symlink there is skipped). A record that can't be read
gives no sample.
Reads: run records of the main checkout's worktrees and archive. Writes: nothing.
Fails: open toward lenient — whatever can't be read lowers the sample count, which only ever leads to the default.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import hookio  # noqa: E402
import runstate  # noqa: E402


def secondsOf(item):
	"""(ended_at, seconds) of a dict with started_at and ended_at stamps, ended after it started; None otherwise."""
	started, ended = runstate.parseStamp(item.get("started_at")), runstate.parseStamp(item.get("ended_at"))
	if started is None or ended is None or ended < started:
		return None
	return ended, (ended - started).total_seconds()


def limitOf(samples, name, limits):
	"""(seconds, basis): the limit of step name from samples [(ended_at, seconds)] (module doc); basis says which
	rule gave it, for the reason a person reads."""
	newest = [s for _, s in sorted(samples, key=lambda pair: pair[0], reverse=True)][: limits["step_limit_history_count"]]
	if len(newest) < limits["step_limit_min_samples_count"]:
		seconds = limits["step_limit_default_seconds"][name]
		return seconds, f"the default {seconds / 60:.0f} min ({len(newest)} earlier run(s) of {name}, fewer than " \
			f"{limits['step_limit_min_samples_count']})"
	median = statistics.median(newest)
	factor = limits["step_limit_factor"]
	return median * factor, f"{factor:g} x the median {median / 60:.1f} min of the last {len(newest)} {name} step(s)"


def checkoutsOf(mainDir):
	"""The roots whose run records count: every linked worktree (real paths) and every archived topic directory."""
	roots = []
	listing = hookio.git(str(mainDir), "worktree", "list", "--porcelain") or ""
	main = os.path.realpath(str(mainDir))
	for line in listing.splitlines():
		if line.startswith("worktree ") and os.path.realpath(line[len("worktree "):]) != main:
			roots.append(os.path.realpath(line[len("worktree "):]))
	archive = runstate.archiveOf(mainDir, "")
	try:
		names = sorted(os.listdir(archive))
	except OSError:
		names = []
	for name in names:
		path = os.path.join(archive, name)
		if os.path.isdir(path) and not os.path.islink(path):
			roots.append(path)
	return roots


def countsAsSample(name, step, limits):
	"""True when step (a record's step dict) is a done step whose outcome step_limit_sample_outcomes lets count."""
	if step.get("state") != "done":
		return False
	listed = (limits.get("step_limit_sample_outcomes") or {}).get(name)
	return listed is None or (isinstance(listed, list) and step.get("outcome") in listed)


def recordSamples(roots, name, limits=None):
	"""[(ended_at, seconds)] of step name's counting last attempts in every run record under roots."""
	limits = limits or runstate.settings()
	samples = []
	for root in roots:
		records, _legacy = runstate.runNumbers(root)
		for run in sorted(records):
			record, _problem = runstate.readRecord(root, run)
			step = ((record or {}).get("steps") or {}).get(name) or {}
			found = secondsOf(step) if countsAsSample(name, step, limits) else None
			if found:
				samples.append(found)
	return samples


def stepSamples(mainDir, name, limits=None):
	"""The samples of step name in the main checkout's repository (module doc); [] without a main checkout."""
	if not mainDir or not os.path.isdir(str(mainDir)):
		return []
	return recordSamples(checkoutsOf(mainDir), name, limits)


def defaultLimit(name, limits=None):
	"""(seconds, basis) of step name's time limit: its step_limit_default_seconds. KeyError when it is absent."""
	seconds = (limits or runstate.settings())["step_limit_default_seconds"][name]
	return seconds, f"the default {seconds / 60:.0f} min (step_limit_default_seconds)"


HISTORY_ERRORS = (OSError, KeyError, TypeError, ValueError, homeconfig.ConfigError)


def mergeSlowLimit(mainDir, limits=None):
	"""(seconds, basis) after which a running merge is told as slow; never raises. History unreadable -> the
	default; the default unreadable too -> (None, why): no slow alert."""
	try:
		limits = limits or runstate.settings()
		return limitOf(stepSamples(mainDir, "merge", limits), "merge", limits)
	except HISTORY_ERRORS as error:
		try:
			seconds, _basis = defaultLimit("merge", limits)
		except HISTORY_ERRORS:
			return None, f"step_limit_default_seconds unreadable ({type(error).__name__}: {error})"
		return seconds, f"the default {seconds / 60:.0f} min (merge history unreadable: {error})"
