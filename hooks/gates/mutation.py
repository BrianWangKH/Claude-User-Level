#!/usr/bin/env python3
"""Mutation testing for the code reviewer: the hook runs the mutants, the reviewer only judges.

Events (all for agent_type code-reviewer; a mutate-request of any other caller is refused, every other event of
theirs returns at once):
- PreToolUse on any tool, run as `mutation.py start`, started detached by hook-entry.py's `pre` entry (step
  mutation-start, only when no earlier step denied the call): the automatic scan, started by the
  reviewer's first tool call (later calls find it running or done and return at once). Scratch copy of the checkout, the
  coverage command as baseline (must pass; {changed_dirs} filled with the changed files' directories,
  qg_common.measureCoverage), then text mutants (qg_mutate) on changed lines that the
  baseline executed and no exclusion marker covers, mutation_max of them, each run with the test
  command and a timeout of max(baseline x factor, baseline + min_extra), the baseline's seconds scaled by its
  worker count over the run's (mutantTimeout, never below 1: a run with fewer workers than the baseline's is slower for
  reasons that aren't the mutant). Every run takes its worker count from the ledger (qg_common.workerGrant): a
  {workers} command gets the grant, a mutant run built from select.pytest carries -x and so runs without xdist
  (-n 0, one process). Result:
  .hook-only/hook-read-only/mutation/auto-<fingerprint>.json, with the scan's start (`at`) and end (`end`) times and,
  for a rescan (only test files changed), `rescan`: dispatch_guard.py times the next review's scan wait from them.
  Prints nothing.
  The selected mutants run on min(quality mutation_parallel_max, their number) slots at once (slotCount; 1: one after
  another on the one scratch copy). Each slot has its own scratch copy (made from the first once the
  baselines ran: mutants edit their file in place) and its own cache of selections that pass unmutated; slots take the
  mutants in select order, every run keeps its own grant from the suite ledger, and the result is settled in select
  order as a serial scan would record it (settle): same content, same order. A mutant that timed out, or one of whose
  runs was killed by a signal (the outcome's killedBySignal: an OOM kill or any other signal), or that ended unjudged
  (no usable test result), while other slots ran is rerun alone afterwards with the same timeout, and only that status
  counts (contention must never make a timeout or a kill). An ordinary test failure counts as caught at once, as in a
  serial scan. A run that never starts stops its language's later mutants (running ones are
  cancelled), as serially; a missing sandbox, the gate's deadline or any other error cancels every slot: each running
  command's process group is killed and its ledger hold released (qg_common.runCommand's cancel), the slots are
  joined, then the error is raised as serially. The result counts the mutant runs that started without room in the
  ledger (waited_runs).
  A language with "select" (kind pytest-contexts) narrows the work: the baseline runs its tests with
  per-test coverage contexts over the changed files' directories only, each mutant runs only the tests
  that executed its line (one with no known test runs the "fallback" tests: with "fallback_by_name" the test
  files that name its file, for code tests run in a subprocess), a survivor stays one (the reviewer judges it),
  and a catch counts only when the same selection passes on the unmutated code (else the whole test command
  decides); a later scan where only
  test files changed (guard-paths tests, named like tests) keeps the invalid mutants and the caught ones
  whose catching test file is unchanged, and reruns the rest on their tests plus the changed files.
- PreToolUse Bash `mutate-request <spec.json>` (sync, plain `mutation.py`; its own settings registration,
  `if: Bash(mutate-request *)`): the reviewer's own
  mutants, a JSON list of {"file", "line", "find", "replace"} (at most manual_max). Run in a fresh
  scratch copy; the call is denied with the result table as the reason (that is the answer). Run like
  the scan's mutants (runOne): a language with "select" gets one context baseline over the mutated
  lines and each mutant runs only the tests that executed its line, with the same catch rule (a survivor
  stays one); without "select", a baseline of the test command and every mutant on it. The reviewer's Bash
  call is held meanwhile, so the wait is marked (markWait, limit hook_timeouts) and taken out of
  its time budget (excludeWait), as at the hand-back. Without both, the scan's wait would count as the reviewer's own time.
- PreToolUse SubagentHandback (sync; hook-entry.py's `handback` entry, after report_check.py): waits for the automatic scan of the current fingerprint (or starts
  it detached if none is running, spawnScan: never inside the hook, which ends with the worker), then, once per reviewer and fingerprint, denies the hand-back with the
  survivors and any failing baseline, so the report the orchestrator gets already holds the judgement.
  The wait is taken out of the reviewer's time budget (budget_state.excludeWait, in a finally); while it lasts,
  budget_state.markWait marks it in the budget state so status displays show waiting, not overrun. A hook
  Claude Code cancels at its timeout runs no finally: subagent_budget.py settles the mark it leaves
  (budget_state.releaseOrphanWait). At Stop after a
  hand-back the report is already out, so a scan the Stop waits for would end after the orchestrator's last turn.
- SubagentStop (hook-entry.py's `stop` entry): the same, as a block, for a reviewer that ends without a hand-back (and a no-op
  once the hand-back gate delivered for this fingerprint).
Every outcome of that delivery point is also written, counts only, to
.hook-only/quality/mutation-<agent_id>-<fingerprint>.json, which sessions can read (hook-read-only
can't be): all caught (no survivor, no failed baseline, no unjudged mutant: nothing to judge, so the reviewer hears
nothing), survivors or unjudged mutants delivered, no result within mutation_wait_seconds, or no sandbox. So the all-caught and no-result
cases leave a readable trace; no result within the wait denies the hand-back once, so
the report says the scan didn't finish; it is marked apart (noresult-<agent_id>-<fingerprint>),
so the same reviewer, resumed later, still gets the result once the scan has one.
A review whose dispatch prompt starts with "Merge review:" (dispatch-guard leaves merge-review-pending)
gets no automatic scan; manual mutants still run. The flag is claimed by that reviewer's first start
call or its stop (merge-<agent_id>); seen-<agent_id> marks a reviewer that already passed that point.

Status: caught (the run exited with a code the language lists in failed_exit_codes), timeout (counts as caught),
survived (exit 0), invalid (the mutant doesn't build or breaks collection: the language's invalid_exit_codes /
invalid_patterns, or a Python syntax error), unjudged (any other result: a run a signal killed, an odd exit code, no
usable result, or a language without failed_exit_codes: no test result, never a catch; its reason is kept, and the
reviewer is told to report it as not verified). Every run is read through the outcome of qg_common.runGranted's
RunResult (verdict, exitedWith, describe), never an exit code of this file's own. State and results live in hook-read-only: agents can't read them, the reviewer
gets only what the hook returns. Config: qg_common.loadConfig (without .claude/quality-gates.json the
languages detected from the tracked files run on their home profiles; nothing to do only when there is
nothing to gate). Fails: closed on PreToolUse — any exception exits 2 with the error (hookrun.py), which
denies the hand-back or the mutate-request call; open at SubagentStop and in the start mode (stderr). Besides,
where a gate would otherwise say nothing:
- a baseline command that never starts (qg_common.NotStarted) or writes no coverage report is a failed
  baseline whose line names the command's key and where its value comes from (qg_common.commandHint), and
  a mutant run that never starts ends the language's mutants the same way: never a catch;
- a config that doesn't load (homeconfig.ConfigError: a tool a command needs is missing) holds the
  reviewer's hand-back once (Stop: blocks once) with the error, as a missing sandbox does;
- "select" that can't be used (its context run doesn't start or fails, or the data holds no per-test
  contexts: pytest-cov before 7.1) falls back to the whole test command per mutant (selectBaseline), and
  the result's "select_fallback" lines say so; they reach the reviewer with the survivors, and the
  delivery summary, and a reviewer's own mutants get the same line. A changed language with no usable test tool (no coverage or
  test command, or a bare tool name not on PATH: qg_common.withoutUnmeasured, loadConfig's unmeasured) is not scanned: a
  `mutation: not measured: <lang>` line goes among the delivered lines (once, with the survivors, or alone when nothing else
  is delivered) and the delivery summary has an `unmeasured` entry.
A language enabled automatically gets a line saying so in what reaches the reviewer.
"""
import contextvars
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import clock
import hookonly
import qg_common
import qg_complexity
import qg_mutate

AGENT = "code-reviewer"
STALE_SECONDS = 7 * 86400
MERGE_FLAG = "merge-review-pending"
SELECT_KIND = "pytest-contexts"
PYTEST_FILES = ("test_*.py", "*_test.py")  # pytest's default python_files
NO_TESTS = 5  # pytest's exit code when nothing was collected
SCAN_POLL_SECONDS = 5  # how often a waiting hand-back or stop looks for the scan's result
CAUGHT_BY = re.compile(r"^FAILED (.+?)(?: - .*)?$", re.M)


class RunContext:
	"""What the runs of one mutant share (runUnderBaseline reads it from _run): cancel, the threading.Event that stops
	them (None: nothing can), waited, how many of them were started by the ledger without room, and signalled, whether
	any of them was killed by a signal (killedBySignal)."""

	def __init__(self, cancel=None):
		self.cancel, self.waited, self.signalled = cancel, 0, False


_run = contextvars.ContextVar("mutation_run", default=None)  # this thread's RunContext; a new thread starts with none


def mutationDir(root):
	directory = hookonly.stateDir(root, "mutation", strict=True)
	os.makedirs(directory, exist_ok=True)
	return directory


def copyCheckout(root, dest, excludes):
	"""Scratch copy without excluded paths ("dir/" = from the root, a bare name = anywhere). The hooks' own state
	(.hook-only, hookonly.NAME) is always left out: never test input, and other hooks rewrite it meanwhile, so
	a repo without scratch_exclude (a config of detected languages alone) can't break the copy."""
	anchored = [e.rstrip("/") for e in excludes if e.endswith("/")] + [hookonly.NAME]
	names = {e for e in excludes if not e.endswith("/")}

	def ignore(directory, entries):
		rel = os.path.relpath(directory, root)
		skip = []
		for entry in entries:
			path = entry if rel == "." else os.path.join(rel, entry)
			if entry in names or path in anchored:
				skip.append(entry)
		return skip

	shutil.copytree(root, dest, ignore=ignore, symlinks=True)


def classify(outcome, tail, langConfig):
	"""The status of a mutant run (module doc). Positive evidence only: caught needs a code the language lists in
	failed_exit_codes; an invalid pattern counts on a run that failed, never on one with no usable result; every other
	result is unjudged."""
	verdict = outcome.verdict(qg_common.failedCodes(langConfig))
	if verdict == qg_common.TIMED_OUT:
		return "timeout"
	if verdict == qg_common.PASSED:
		return "survived"
	if outcome.exitedWith(langConfig.get("invalid_exit_codes") or []) or (verdict == qg_common.FAILED
			and any(p in tail for p in langConfig.get("invalid_patterns") or [])):
		return "invalid"
	return "caught" if verdict == qg_common.FAILED else "unjudged"


def recordStatus(mutant, status, outcome, langConfig, **fields):
	"""Sets status and fields on mutant; an unjudged one also gets its reason (what the outcome says, naming
	failed_exit_codes when the language has none), and a mutant judged now loses the reason of an earlier run."""
	mutant.pop("reason", None)
	mutant.update({"status": status, **fields})
	if status == "unjudged":
		mutant["reason"] = qg_common.describeRun(outcome, langConfig, "failed_exit_codes")


def keepWorkers(root, scratch):
	"""The mapping for expanding a command that workerGrant runs later: {workers} stays in it."""
	return {"repo": root, "root": scratch, **qg_common.KEEP_WORKERS}


def runUnderBaseline(argv, scratch, repo, langConfig, baseline, protect):
	"""(outcome, output tail) of argv (still holding {workers}) on the scratch copy, with the worker count its final
	argv gets (qg_common.runGranted). The timeout follows that count (recordTimeout); the wait for the grant is bounded
	by the longest timeout the run could get, with one worker. Under a RunContext (_run) the run takes its cancel event
	(qg_common.Cancelled once it is set) and a start without room is counted in it."""
	mapping = {"repo": repo, "root": scratch}
	context = _run.get()
	result = qg_common.runGranted(argv, None, os.path.join(scratch, langConfig.get("cwd", "")),
		qg_common.commandEnv(langConfig, mapping), recordTimeout(baseline), "test",
		runTimeout=lambda workers: recordTimeout(baseline, workers), cancel=context.cancel if context else None,
		writable=[scratch], readable=[repo], protect=protect)
	if context is not None and result.waited:
		context.waited += 1
	if context is not None and result.outcome.killedBySignal():
		context.signalled = True
	return result.outcome, result.tail


def runMutant(scratch, repo, path, mutatedText, langConfig, baseline, protect=(), argv=None):
	"""(status, outcome, output tail) of argv (default: the language's test command) on the mutant (outcome None for a
	mutant that doesn't compile: no run); baseline is the record of the baseline run (baselineRecord), which gives the
	run's timeout."""
	target = os.path.join(scratch, path)
	with open(target, encoding="utf-8") as f:
		original = f.read()
	if path.endswith(".py"):
		try:
			compile(mutatedText, path, "exec")
		except SyntaxError:
			return "invalid", None, ""
	try:
		with open(target, "w", encoding="utf-8") as f:
			f.write(mutatedText)
		outcome, tail = runUnderBaseline(argv or qg_common.expand(langConfig["test"], keepWorkers(repo, scratch)), scratch,
			repo, langConfig, baseline, protect)
		return classify(outcome, tail, langConfig), outcome, tail
	finally:
		with open(target, "w", encoding="utf-8") as f:
			f.write(original)


def selectConfig(langConfig):
	"""The language's test selection ("select" with kind pytest-contexts), or None: every mutant runs the
	whole test command."""
	sel = langConfig.get("select")
	return sel if isinstance(sel, dict) and sel.get("kind") == SELECT_KIND else None


def withoutSelect(langConfig):
	return {k: v for k, v in langConfig.items() if k != "select"}


def hasTestContexts(info):
	"""False when executed lines exist but none ran under a test context (the data holds none)."""
	lineContexts = [contexts for entry in info.values() for contexts in (entry.get("contexts") or {}).values()]
	return not lineContexts or any(context for contexts in lineContexts for context in contexts)


def timing(seconds, workers=1):
	"""What a baseline run took and with how many worker processes: the part of the baseline record that is kept."""
	return {"seconds": seconds, "workers": workers}


def selectBaseline(scratch, root, langConfig, sel, files, tmp, limits, protect):
	"""(info, timing, why): contextBaseline, and why its result can't drive the selection (None when it can):
	its command didn't start, it didn't pass (maybe only the selection: the caller's whole-command baseline tells a
	red suite apart), or the coverage data holds no per-test contexts."""
	try:
		info, outcome, ran, tail = contextBaseline(scratch, root, langConfig, sel, files, tmp, limits, protect)
	except qg_common.NotStarted as error:
		return None, timing(0), f"its command didn't start ({error})"
	if info is None:
		return None, ran, f"its context run failed ({outcome.describe()}: {qg_common.lastLines(tail, 2)})"
	if not hasTestContexts(info):
		return None, ran, "the coverage data holds no per-test contexts (pytest-cov 7.1+ needed)"
	return info, ran, None


def fallbackNote(lang, why):
	return f"{lang}: test selection not used, {why}; every mutant ran the whole test command"


def contextBaseline(scratch, root, langConfig, sel, files, tmp, limits, protect):
	"""Baseline of a language with "select": its tests under coverage with per-test contexts, measuring only
	the directories of the changed files (the mutants' files), then qg_cov_contexts.py in the project's own
	Python. (info or None, outcome, timing, tail); info: {path: {"executed", "contexts"}} for the
	changed lines. The outcome is followed by the run's timing (its seconds and workers); when info is None it is the
	outcome of the run that didn't pass."""
	out = tempfile.mkdtemp(prefix="cov-", dir=tmp)
	mapping = {"repo": root, "root": scratch}
	cwd = os.path.join(scratch, langConfig.get("cwd", ""))
	env = qg_common.commandEnv(langConfig, mapping)
	env["COVERAGE_FILE"] = os.path.join(out, ".coverage")
	targets = qg_common.changedDirs(scratch, cwd, files)
	argv = (pytestArgv(sel, root, scratch, langConfig) + ["--cov-branch", "--cov-context=test", "--cov-report="]
		+ [f"--cov={target}" for target in targets])
	result = qg_common.runGranted(argv, None, cwd, env, limits["coverage_timeout_seconds"],
		"select.pytest", writable=[scratch, out], readable=[root], protect=protect)
	ran = timing(result.seconds, result.workers)
	if result.outcome.verdict(qg_common.failedCodes(langConfig)) != qg_common.PASSED:
		return None, result.outcome, ran, result.tail
	helper = os.path.join(out, "qg_cov_contexts.py")
	shutil.copy(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "qg_cov_contexts.py"), helper)
	want, report = os.path.join(out, "want.json"), os.path.join(out, "contexts.json")
	with open(want, "w", encoding="utf-8") as f:
		json.dump({"root": scratch, "files": {path: sorted(lines) for path, lines in files.items()}}, f)
	read = qg_common.runCommand(qg_common.expand(sel["python"], mapping) + [helper, env["COVERAGE_FILE"],
		want, report], cwd, env, limits["coverage_timeout_seconds"], writable=[scratch, out], readable=[root],
		protect=protect)
	if read.outcome.verdict(qg_common.failedCodes(langConfig)) != qg_common.PASSED or not os.path.isfile(report):
		return None, read.outcome, ran, "reading coverage contexts: " + read.tail
	return qg_common.loadJson(report), result.outcome, ran, result.tail


def pytestArgv(sel, root, scratch, langConfig):
	"""The selection's pytest command, rooted at its working directory: node ids (contexts, -x output) are
	relative to pytest's rootdir, which an ini file above the scratch copy could otherwise move. {workers} stays in it
	for qg_common.workerGrant, which decides per run from the final argv."""
	cwd = os.path.join(scratch, langConfig.get("cwd", ""))
	return qg_common.expand(sel["pytest"], keepWorkers(root, scratch)) + [f"--rootdir={os.path.normpath(cwd)}"]


def nodesOf(contexts):
	"""Test node ids from pytest-cov contexts ("<node id>|run"); "" (no test context) is left out."""
	return sorted({context.rsplit("|", 1)[0] for context in contexts if context})


_testTexts = {}  # test file path -> text, read once per process (namingTests)
_testTextsLock = threading.Lock()  # the slots of a parallel scan share _testTexts


def namingTests(cwd, target, path):
	"""The test files (test_*.py) under cwd/target whose text names the mutated file path, relative to cwd: its
	file name (a script a test starts by path, e.g. auto-merge.py, whose lines run in a subprocess and so belong
	to no test context) or, when the name without .py is a Python identifier, that name as a whole word (a module
	a test imports)."""
	base = os.path.basename(path)
	stem = os.path.splitext(base)[0]
	pattern = re.compile("|".join([re.escape(base)] + ([rf"\b{re.escape(stem)}\b"] if stem.isidentifier() else [])))
	found = []
	for dirpath, dirs, names in os.walk(os.path.join(cwd, target)):
		dirs[:] = sorted(d for d in dirs if d != "__pycache__")
		for name in sorted(names):
			if not (name.startswith("test_") and name.endswith(".py")):
				continue
			full = os.path.join(dirpath, name)
			with _testTextsLock:
				if full not in _testTexts:
					try:
						with open(full, encoding="utf-8") as f:
							_testTexts[full] = f.read()
					except (OSError, UnicodeDecodeError):
						_testTexts[full] = ""
				text = _testTexts[full]
			if pattern.search(text):
				found.append(os.path.relpath(full, cwd))
	return sorted(found)


def fallbackArgv(scratch, root, langConfig, sel, path):
	"""The tests for a mutant whose line no test context holds: with "fallback_by_name", the test files under the
	"fallback" directory that name the mutated file (namingTests); else, or when none does, the tests of the
	mutant's component ("fallback", e.g. "{component}/tests", the path's first directory); the whole test command
	when there is no such directory. {component} is the only placeholder "fallback" takes: the load refuses any other
	brace (qg_common.checkBraces), so the format below can't raise."""
	mapping = keepWorkers(root, scratch)
	pattern = sel.get("fallback")
	if pattern:
		target = pattern.format(component=path.split("/")[0])
		cwd = os.path.join(scratch, langConfig.get("cwd", ""))
		if os.path.isdir(os.path.join(cwd, target)):
			named = namingTests(cwd, target, path) if sel.get("fallback_by_name") else []
			return pytestArgv(sel, root, scratch, langConfig) + ["-x", *(named or [target])]
	return qg_common.expand(langConfig["test"], mapping)


def caughtBy(tail):
	match = CAUGHT_BY.search(tail)
	return match.group(1).strip() if match else None


def passesUnmutated(scratch, root, langConfig, argv, baseline, protect, unmutated):
	"""True when argv passes on the unmutated scratch copy (cached in unmutated by argv)."""
	key = tuple(argv)
	if key not in unmutated:
		outcome, _ = runUnderBaseline(argv, scratch, root, langConfig, baseline, protect)
		unmutated[key] = outcome.verdict(qg_common.failedCodes(langConfig)) == qg_common.PASSED
	return unmutated[key]


def runSelected(scratch, root, mutant, mutatedText, langConfig, sel, baseline, protect, nodes, partial, unmutated):
	"""Runs only the tests that executed the mutated line (nodes; none known: the fallback tests, fallbackArgv):
	- a survivor of a full match (every run of the line under a known test) stays a survivor: it goes to the
	  reviewer, who judges it, so a wrong one costs a look, never a weaker check (the conservative direction);
	  (a survivor is not rerun with the whole suite, which would cost a full suite each);
	- a survivor of a partial match (partial: the line also ran with no test context, in a subprocess, so a test
	  that runs it may be missing) is rerun with the fallback tests (fallbackArgv: with "fallback_by_name" the test
	  files that name its file; else the fallback directory or the whole test command), under the same catch rule
	  below (a catch there counts only when those tests pass on the unmutated code);
	- a run that collected nothing is rerun with the whole test command (the mutant has no verdict otherwise);
	- a catch may only mean the selected tests fail together without the mutant (one relies on state a test
	  left out of the selection left, or a test in it pollutes another), so a catch counts only when the
	  same selection passes on the unmutated code (unmutated caches the answer per selection); otherwise
	  the whole test command decides (a false catch would hide a weak test).
	Sets status, caught_by, tests and partial on mutant."""
	full = qg_common.expand(langConfig["test"], keepWorkers(root, scratch))

	def judged(selection):
		"""((status, outcome, tail), whether the whole test command decided) of the mutant on selection, the catch and
		empty-selection rules applied (above); an unjudged result stands as it is."""
		result = runMutant(scratch, root, mutant["file"], mutatedText, langConfig, baseline, protect, selection)
		status, outcome, _ = result
		if selection == full:
			return result, True
		if (outcome is not None and outcome.exitedWith([NO_TESTS])) or (status == "caught"
				and not passesUnmutated(scratch, root, langConfig, selection, baseline, protect, unmutated)):
			return runMutant(scratch, root, mutant["file"], mutatedText, langConfig, baseline, protect, full), True
		return result, False

	argv = pytestArgv(sel, root, scratch, langConfig) + ["-x", *nodes] if nodes else fallbackArgv(scratch, root, langConfig, sel, mutant["file"])
	(status, outcome, tail), decidedByFull = judged(argv)
	# a survivor the whole test command already judged is final: a narrower retry can't add anything
	if status == "survived" and nodes and partial and not decidedByFull:
		retry = fallbackArgv(scratch, root, langConfig, sel, mutant["file"])
		if retry != argv:
			(status, outcome, tail), _ = judged(retry)  # a catch here must pass the same unmutated check
	recordStatus(mutant, status, outcome, langConfig, caught_by=caughtBy(tail) if status == "caught" else None, tests=nodes,
		partial=partial)


def runOne(scratch, root, mutant, mutatedText, langConfig, baseline, protect, contexts, unmutated):
	"""Runs one mutant ({"file", "line"}) as the scan and mutate-request both do and sets its status and
	caught_by: with "select", only the tests whose coverage contexts (contexts: contextBaseline's info for
	the language) executed its line (runSelected); without, the whole test command."""
	sel = selectConfig(langConfig)
	if sel:
		lineContexts = (contexts or {}).get(mutant["file"], {}).get("contexts", {}).get(str(mutant["line"]), [])
		runSelected(scratch, root, mutant, mutatedText, langConfig, sel, baseline, protect, nodesOf(lineContexts),
			"" in lineContexts, unmutated)
	else:
		status, outcome, _ = runMutant(scratch, root, mutant["file"], mutatedText, langConfig, baseline, protect)
		recordStatus(mutant, status, outcome, langConfig, caught_by=None)


def snapshot(root, base):
	"""{path: sha256 or None (deleted)} of every path the branch changed, untracked files included."""
	paths = {p for p in qg_common.git(root, "diff", "--name-only", "--no-renames", base, "--").splitlines() if p}
	paths |= set(qg_common.untracked(root))
	out = {}
	for path in sorted(paths):
		try:
			with open(os.path.join(root, path), "rb") as f:
				out[path] = hashlib.sha256(f.read()).hexdigest()
		except OSError:
			out[path] = None
	return out


def isTestFile(path, sel):
	name = os.path.basename(path)
	return any(fnmatch.fnmatch(name, pattern) for pattern in (sel.get("test_files") or PYTEST_FILES))


def reusable(directory, base, snap, config):
	"""(previous result, changed paths) when, since the newest clean scan of the same base, only test files
	changed: in the guard-paths tests (or qaConfig), named like tests, of a language with "select". A
	changed conftest, helper or fixture can change tests that didn't change, so it means a full scan."""
	best = None
	for name in os.listdir(directory):
		if not (name.startswith("auto-") and name.endswith(".json")):
			continue
		try:
			old = qg_common.loadJson(os.path.join(directory, name))
		except (OSError, ValueError):
			continue
		if (old.get("base") != base or "snapshot" not in old or not old.get("results") or old.get("baseline_failed")
				or old.get("sandbox_unavailable") or old.get("select_fallback")):
			continue
		if best is None or old["at"] > best["at"]:
			best = old
	if best is None:
		return None
	changed = sorted(p for p in set(snap) | set(best["snapshot"]) if snap.get(p) != best["snapshot"].get(p))
	if not changed:
		return None
	for path in changed:
		lang = qg_common.languageOf(path, config)
		sel = selectConfig(config["languages"][lang]) if lang else None
		if not (sel and qg_common.isExcluded(path, config.get("test_paths") or []) and isTestFile(path, sel)):
			return None
	return best, changed


def rescan(root, config, limits, scratch, previous, changed, result):
	"""A later scan where only test files changed: keeps what the change can't affect (invalid mutants, and
	caught ones whose catching test file is unchanged) and reruns the rest on their old tests plus the
	changed test files. The changed tests must pass unmutated first, or every rerun would count as caught."""
	protect = config.get("protect") or []
	result["rescan"] = True  # its baselines are the previous scan's, so its time isn't a full scan's
	present = {}
	for path in changed:
		if os.path.isfile(os.path.join(scratch, path)):
			present.setdefault(qg_common.languageOf(path, config), []).append(path)
	for lang, paths in present.items():
		langConfig = config["languages"][lang]
		mapping = {"repo": root, "root": scratch}
		run = qg_common.runGranted(pytestArgv(selectConfig(langConfig), root, scratch, langConfig) + paths, None,
			os.path.join(scratch, langConfig.get("cwd", "")), qg_common.commandEnv(langConfig, mapping),
			limits["coverage_timeout_seconds"], "select.pytest", writable=[scratch], readable=[root], protect=protect)
		if run.outcome.verdict(qg_common.failedCodes(langConfig)) != qg_common.PASSED and not run.outcome.exitedWith([NO_TESTS]):
			result["baseline_failed"].append({"lang": lang, "reason": run.outcome.describe(),
				"tail": " | ".join(run.tail.strip().splitlines()[-3:])[:400]})
	if result["baseline_failed"]:
		return result
	result["candidates"], result["timeouts"] = previous["candidates"], previous["timeouts"]
	result["baselines"] = previous.get("baselines", {})
	changedSet, unmutated = set(changed), {}
	for old in previous["results"]:
		mutant = {k: v for k, v in old.items() if k != "reused"}
		catcher = (old.get("caught_by") or "").split("::")[0]
		if old["status"] == "invalid" or (old["status"] == "caught" and catcher and catcher not in changedSet):
			mutant["reused"] = True
			result["reused"] += 1
			result["results"].append(mutant)
			continue
		lang = mutant["lang"]
		langConfig = config["languages"][lang]
		sel = selectConfig(langConfig)
		mutated = replaceLine(qg_common.readText(scratch, mutant["file"]), mutant["line"], mutant["mutated"])
		baseline = previousBaseline(previous, lang, limits)
		if sel and "tests" in old:
			nodes = [n for n in old["tests"] if n.split("::")[0] not in changedSet] + present.get(lang, [])
			runSelected(scratch, root, mutant, mutated, langConfig, sel, baseline, protect, nodes, old.get("partial", False),
				unmutated)
		else:
			status, outcome, _ = runMutant(scratch, root, mutant["file"], mutated, langConfig, baseline, protect)
			recordStatus(mutant, status, outcome, langConfig, caught_by=None)
		result["results"].append(mutant)
	return result


def replaceLine(text, number, newLine):
	lines = text.splitlines(keepends=True)
	ending = lines[number - 1][len(lines[number - 1].rstrip("\r\n")):]
	lines[number - 1] = newLine + ending
	return "".join(lines)


def mutantTimeout(seconds, limits, baselineWorkers=1, runWorkers=1):
	"""The timeout of a mutant run, from the seconds its baseline took with baselineWorkers processes: the seconds are
	scaled by baselineWorkers / runWorkers first (a run with fewer workers is slower for reasons that aren't the
	mutant; one with more never gets less time), then max(x factor, + min_extra)."""
	scaled = seconds * max(1, baselineWorkers / runWorkers)
	return max(scaled * limits["mutation_timeout_factor"], scaled + limits["mutation_timeout_min_extra_seconds"])


def baselineRecord(ran, limits):
	"""The baseline's timing (timing) with the limits mutantTimeout needs: runMutant's baseline argument."""
	return {**ran, "limits": limits}


def previousBaseline(previous, lang, limits):
	"""The baseline record of lang in an earlier scan's result: its recorded timing, else (a result without per-worker
	baselines) a single-worker baseline with the recorded timeout."""
	ran = (previous.get("baselines") or {}).get(lang)
	return baselineRecord(ran, limits) if ran else {"timeout": previous["timeouts"][lang], "workers": 1}


def recordTimeout(baseline, runWorkers=1):
	"""The timeout of a run with runWorkers processes after the baseline record (mutantTimeout; a record without per-worker
	baselines holds the finished number)."""
	if "timeout" in baseline:
		return baseline["timeout"]
	return mutantTimeout(baseline["seconds"], baseline["limits"], baseline["workers"], runWorkers)


def scan(root, config, limits, directory):
	base = qg_common.defaultBase(root)
	changes = qg_common.sourceChanges(root, base, config)
	result = {"baseline_failed": [], "sandbox_unavailable": None, "results": [], "candidates": 0, "at": clock.now().timestamp(),
		"base": base, "snapshot": snapshot(root, base), "timeouts": {}, "baselines": {}, "reused": 0, "select_fallback": []}
	if not changes:
		return result
	with tempfile.TemporaryDirectory(prefix="qg-mutation-") as tmp:
		scratch = os.path.join(tmp, "repo")
		copyCheckout(root, scratch, config.get("scratch_exclude") or [])
		previous = reusable(directory, base, result["snapshot"], config)
		try:
			if previous:
				return rescan(root, config, limits, scratch, previous[0], previous[1], result)
			fullScan(root, config, limits, scratch, tmp, changes, result)
		except qg_common.SandboxError as error:
			result["sandbox_unavailable"] = str(error)[:400]
		except qg_common.NotStarted as error:
			result["baseline_failed"].append(notStartedEntry(config, "", "a command", error))
	return result


def notStartedEntry(config, lang, what, error, key="test"):
	"""A baseline_failed entry for a command that never started: never a red suite or a catch."""
	hint = f"; {qg_common.commandHint(config, lang, key)}" if lang else ""
	return {"lang": lang or "?", "reason": None, "not_started": True, "tail": f"{what} didn't start: {error}"[:400] + hint}


def coverageBaseline(scratch, root, config, lang, langConfig, tmp, limits, protect, files):
	"""(cover or None, timing, failed entry or None): the language's coverage command on the scratch copy, passing only on
	exit 0 (the entry says why it didn't: its "reason" is what the outcome describes),
	files (the changed paths) filling {changed_dirs}. A changed file the report leaves out gets no mutants,
	like an unexecuted line; crap-gate reports it."""
	ran = []
	try:
		cover, outcome, seconds, tail = qg_common.measureCoverage(scratch, lang, langConfig, os.path.join(tmp, "work"),
			limits["coverage_timeout_seconds"], repo=root, protect=protect, files=files, ran=ran)
	except qg_common.NotStarted as error:
		return None, timing(0), notStartedEntry(config, lang, "the coverage command", error, "coverage")
	ran = timing(seconds, *ran)
	if cover is None:
		return None, ran, {"lang": lang, "reason": outcome.describe(),
			"tail": f"no coverage report: {qg_common.lastLines(tail, 3)}; " + qg_common.commandHint(config, lang, "coverage")}
	if outcome.verdict(qg_common.failedCodes(langConfig)) != qg_common.PASSED:
		return None, ran, {"lang": lang, "reason": qg_common.describeRun(outcome, langConfig, "failed_exit_codes"),
			"tail": qg_common.lastLines(tail, 3)}
	return cover, ran, None


def languageBaseline(scratch, root, config, lang, files, tmp, limits, result):
	"""(effective language config, cover, contexts, timing) for one language, or None after recording a failed
	baseline. A language whose "select" can't be used runs without it (selectBaseline, a fallback line)."""
	langConfig, protect = config["languages"][lang], config.get("protect") or []
	sel = selectConfig(langConfig)
	if sel:
		info, ran, why = selectBaseline(scratch, root, langConfig, sel, files, tmp, limits, protect)
		if why is None:
			return langConfig, {p: {n: 1 for n in v["executed"]} for p, v in info.items()}, info, ran
		result["select_fallback"].append(fallbackNote(lang, why))
		langConfig = withoutSelect(langConfig)
	cover, ran, failed = coverageBaseline(scratch, root, config, lang, langConfig, tmp, limits, protect, files)
	if failed:
		result["baseline_failed"].append(failed)
		return None
	return langConfig, cover, None, ran


def fullScan(root, config, limits, scratch, tmp, changes, result):
	"""Baselines, candidates and the selected mutants' runs into result (module doc)."""
	langs, protect = qg_common.loadLangs(), config.get("protect") or []
	candidates, timeouts, contexts, effective = [], result["timeouts"], {}, {}
	baselines, records = result.setdefault("baselines", {}), {}
	for lang, files in changes.items():
		profile = qg_common.syntaxProfile(langs, lang)  # before the baseline: a language with none is refused, not run
		baseline = languageBaseline(scratch, root, config, lang, files, tmp, limits, result)
		if baseline is None:
			continue
		effective[lang], cover, contexts[lang], ran = baseline
		timeouts[lang], baselines[lang], records[lang] = mutantTimeout(ran["seconds"], limits), ran, baselineRecord(ran, limits)
		for path, lines in files.items():
			text = qg_common.readText(scratch, path)
			covered = {n for n in lines if cover.get(path, {}).get(n, 0) > 0}
			skip = qg_complexity.markedLines(text, profile)
			for mutant in qg_mutate.fileMutants(path, text, covered, profile, skip):
				mutant["lang"] = lang
				candidates.append(mutant)
	result["candidates"] = len(candidates)
	selected = qg_mutate.select(candidates, limits["mutation_max"])

	def runOn(mutant, copy, cache):
		"""runOne of mutant on the scratch copy `copy`, with that slot's cache of selections that pass unmutated."""
		lang = mutant["lang"]
		mutated = replaceLine(qg_common.readText(copy, mutant["file"]), mutant["line"], mutant["mutated"])
		runOne(copy, root, mutant, mutated, effective[lang], records[lang], protect, contexts[lang], cache)

	slots = slotCount(limits, len(selected))
	if slots == 1:
		runSerial(selected, scratch, runOn, config, result)
		return
	copies = [scratch] + [slotCopy(scratch, tmp, k, config) for k in range(1, slots)]
	pool = MutantPool(selected, runOn)
	pool.run(copies)
	pool.rerunContended(scratch)
	result["waited_runs"] = pool.waited
	settle(selected, pool.outcomes, config, result)


def slotCount(limits, selected):
	"""How many mutants run at once: min(quality mutation_parallel_max, selected), at least 1. ValueError for a maximum
	that isn't a whole number of 1 or more (a repo's limits aren't checked at load)."""
	most = limits["mutation_parallel_max"]
	if isinstance(most, bool) or not isinstance(most, int) or most < 1:
		raise ValueError(f"quality mutation_parallel_max must be a whole number of 1 or more, got {most!r}")
	return max(1, min(most, selected))


def slotCopy(scratch, tmp, number, config):
	"""Slot number's own scratch copy, made from the first slot's (the tree the baselines measured)."""
	copy = os.path.join(tmp, f"repo-{number}")
	copyCheckout(scratch, copy, config.get("scratch_exclude") or [])
	return copy


def runSerial(selected, scratch, runOn, config, result):
	"""The selected mutants one after another on the one scratch copy: a run that never starts ends its language's
	mutants (a failed baseline entry, never a catch)."""
	stopped, context, unmutated = set(), RunContext(), {}
	token = _run.set(context)
	try:
		for mutant in selected:
			lang = mutant["lang"]
			if lang in stopped:
				continue
			try:
				runOn(mutant, scratch, unmutated)
			except qg_common.NotStarted as error:
				result["baseline_failed"].append(notStartedEntry(config, lang, "a mutant run", error))
				stopped.add(lang)
				continue
			result["results"].append(mutant)
	finally:
		_run.reset(token)
	result["waited_runs"] = context.waited


DONE, NOT_STARTED, FAILED, CANCELLED = "done", "not_started", "failed", "cancelled"  # MutantPool outcome kinds


def runGuarded(runOn, mutant, copy, cache, context):
	"""(kind, error) of one mutant's run under context: DONE, NOT_STARTED (its language stops), CANCELLED (its cancel
	event was set: never a result), FAILED (anything else: a missing sandbox, the gate's deadline, an error; the whole
	scan stops)."""
	token = _run.set(context)
	try:
		runOn(mutant, copy, cache)
		return DONE, None
	except qg_common.Cancelled:
		return CANCELLED, None
	except qg_common.NotStarted as error:
		return NOT_STARTED, error
	except BaseException as error:  # handed to the main thread, which raises it (settle)
		return FAILED, error
	finally:
		_run.reset(token)


class MutantPool:
	"""The selected mutants run on several slots at once (module doc). outcomes: {select index: (kind, error)}
	(runGuarded's kinds); waited: the runs started without room in the ledger; signalled: the select indexes whose last
	outcome had a run killed by a signal."""

	def __init__(self, selected, runOn):
		self.selected, self.runOn = selected, runOn
		self.lock = threading.Lock()
		self.next, self.waited, self.failed = 0, 0, False
		self.running = {}  # select index -> its cancel event
		self.outcomes = {}
		self.signalled = set()
		self.stoppedAt = {}  # lang -> the lowest select index whose run never started

	def run(self, copies):
		"""One thread per copy until every mutant is taken or the pool stops; joined before it returns, also when this
		thread is interrupted (then every slot is cancelled first, stop)."""
		threads = [threading.Thread(target=self.work, args=(copy,), name=f"mutation-slot-{k}") for k, copy in enumerate(copies)]
		for thread in threads:
			thread.start()
		try:
			for thread in threads:
				thread.join()
		except BaseException:
			self.stop()
			for thread in threads:
				thread.join()
			raise

	def stop(self):
		"""No mutant is taken any more and every running one is cancelled."""
		with self.lock:
			self.failed = True
			for event in self.running.values():
				event.set()

	def take(self):
		"""(index, cancel event) of the next mutant in select order, or None: none left, or the pool stopped. A mutant
		of a language a lower index stopped is dropped, as a serial scan skips it."""
		with self.lock:
			while self.next < len(self.selected) and not self.failed:
				index = self.next
				self.next += 1
				if index > self.stoppedAt.get(self.selected[index]["lang"], index):
					continue
				self.running[index] = threading.Event()
				return index, self.running[index]
			return None

	def work(self, copy):
		cache = {}  # this slot's selections that pass unmutated (passesUnmutated)
		while True:
			task = self.take()
			if task is None:
				return
			index, cancel = task
			context = RunContext(cancel)
			kind, error = runGuarded(self.runOn, self.selected[index], copy, cache, context)
			self.finish(index, kind, error, context.waited, context.signalled)

	def finish(self, index, kind, error, waited, signalled=False):
		"""Records index's outcome and whether a run of it was killed by a signal; a run that never started cancels its
		language's running mutants after it, any other error every running mutant."""
		with self.lock:
			self.running.pop(index, None)
			self.outcomes[index] = (kind, error)
			self.waited += waited
			if signalled:
				self.signalled.add(index)
			else:
				self.signalled.discard(index)
			if kind == NOT_STARTED:
				lang = self.selected[index]["lang"]
				self.stoppedAt[lang] = min(index, self.stoppedAt.get(lang, index))
				for other, event in self.running.items():
					if other > index and self.selected[other]["lang"] == lang:
						event.set()
		if kind == FAILED:
			self.stop()

	def rerunContended(self, copy):
		"""Every mutant that timed out, ended unjudged, or had a run killed by a signal, while other slots ran is run again alone, in
		select order, on copy with a fresh cache (a selection that timed out unmutated under load must be tried again too)
		and the same timeout; that outcome replaces the first and is final. Nothing more after a failure (the scan stops there); a language a lower index stopped is
		skipped."""
		for index, mutant in enumerate(self.selected):
			if self.failed:
				return
			kind, _ = self.outcomes.get(index, (None, None))
			contended = mutant.get("status") in ("timeout", "unjudged") or index in self.signalled
			if kind != DONE or not contended or index > self.stoppedAt.get(mutant["lang"], index):
				continue
			context = RunContext()
			kind, error = runGuarded(self.runOn, mutant, copy, {}, context)
			self.finish(index, kind, error, context.waited, context.signalled)


def settle(selected, outcomes, config, result):
	"""The pool's outcomes into result in select order, as a serial scan records them: a run that never started adds
	its failed baseline entry and ends its language's later mutants; the first failure is raised; a cancelled mutant is
	never recorded. A mutant with no outcome and no stop before it can't be: RuntimeError, never a silent gap."""
	stopped = set()
	for index, mutant in enumerate(selected):
		lang = mutant["lang"]
		if lang in stopped:
			continue
		kind, error = outcomes.get(index, (None, None))
		if kind == DONE:
			result["results"].append(mutant)
		elif kind == NOT_STARTED:
			result["baseline_failed"].append(notStartedEntry(config, lang, "a mutant run", error))
			stopped.add(lang)
		elif kind == FAILED:
			raise error
		elif not any(k == FAILED for k, _ in outcomes.values()):
			raise RuntimeError(f"mutation: mutant {index} ({mutant['file']}:{mutant['line']}) neither ran nor was stopped")


def pidAlive(pid):
	try:
		os.kill(pid, 0)
		return True
	except ProcessLookupError:
		return False
	except PermissionError:
		return True


def lockHolder(lockFile):
	try:
		with open(lockFile, encoding="utf-8") as f:
			pid = int(f.read().strip() or "0")
	except (OSError, ValueError):
		return None
	return pid if pid and pidAlive(pid) else None


def runAuto(root, config, limits, directory, fp):
	"""Runs the automatic scan for fp unless it exists or another process is running it."""
	resultFile = os.path.join(directory, f"auto-{fp}.json")
	lockFile = os.path.join(directory, f"auto-{fp}.lock")
	if os.path.isfile(resultFile):
		return
	if os.path.exists(lockFile):
		if lockHolder(lockFile):
			return
		os.remove(lockFile)
	# The lock appears with its pid already in it (written aside, then linked: atomic, and fails if it exists), so
	# no waiter ever reads an empty lock as a dead holder and starts a second scan.
	claim = f"{lockFile}.{os.getpid()}"
	with open(claim, "w", encoding="utf-8") as f:
		f.write(str(os.getpid()))
	try:
		os.link(claim, lockFile)
	except FileExistsError:
		return
	finally:
		os.remove(claim)
	try:
		result = scan(root, config, limits, directory)
		result["end"] = clock.now().timestamp()
		tmpFile = resultFile + ".tmp"
		with open(tmpFile, "w", encoding="utf-8") as f:
			json.dump(result, f)
		os.replace(tmpFile, resultFile)
	finally:
		try:
			os.remove(lockFile)
		except FileNotFoundError:
			pass


def removeStale(directory):
	limit = clock.now().timestamp() - STALE_SECONDS
	for name in os.listdir(directory):
		path = os.path.join(directory, name)
		try:
			if os.path.getmtime(path) < limit:
				os.remove(path)
		except OSError:
			pass


def isMergeReview(directory, agentId):
	"""True for a merge review: claims a fresh merge-review-pending flag on the reviewer's first call."""
	mine = os.path.join(directory, f"merge-{agentId}")
	if os.path.isfile(mine):
		return True
	seen = os.path.join(directory, f"seen-{agentId}")
	if os.path.isfile(seen):
		return False
	open(seen, "w").close()
	flag = os.path.join(directory, MERGE_FLAG)
	if os.path.isfile(flag) and clock.now().timestamp() - os.path.getmtime(flag) < 3600:
		try:
			os.replace(flag, mine)
			return True
		except FileNotFoundError:
			return False
	return False


def spawnScan(data):
	"""Starts the automatic scan detached (start mode, as hook-entry.py's mutation-start step does), so it outlives
	the hook that waits for it: a hand-back or stop hook ends with the worker, and a scan run inside it would be lost,
	so every resume would start the scan over. The input goes as a PreToolUse (start mode takes only that event)."""
	runner = subprocess.Popen([sys.executable, os.path.realpath(__file__), "start"], stdin=subprocess.PIPE,
		stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
	runner.stdin.write(json.dumps({**data, "hook_event_name": "PreToolUse"}).encode())
	runner.stdin.close()
	return runner


def onStart(data, root, config, limits, directory):
	if isMergeReview(directory, data.get("agent_id") or "unknown"):
		return
	fp = qg_common.fingerprint(root, qg_common.defaultBase(root))
	runAuto(root, config, limits, directory, fp)


def survivorReason(data, root, config, limits, directory):
	"""The survivors (and red baselines) for the reviewer to judge, once per fingerprint, or None."""
	agentId = data.get("agent_id") or "unknown"
	if isMergeReview(directory, agentId):
		return None
	fp = qg_common.fingerprint(root, qg_common.defaultBase(root))
	delivered = os.path.join(directory, f"delivered-{agentId}-{fp}")
	if os.path.isfile(delivered):
		return None
	resultFile = os.path.join(directory, f"auto-{fp}.json")
	# "No result" is told once and marked apart from a delivery: the same reviewer (resumed in a later run) still
	# gets the result once the scan of this fingerprint has one.
	noResult = os.path.join(directory, f"noresult-{agentId}-{fp}")
	if os.path.isfile(noResult) and not os.path.isfile(resultFile):
		return None
	left = qg_common.remaining()
	deadline = time.time() + min(limits["mutation_wait_seconds"], left if left is not None else float("inf"))
	runner = None
	while not os.path.isfile(resultFile) and time.time() < deadline:
		if not lockHolder(os.path.join(directory, f"auto-{fp}.lock")):
			if runner is None:
				runner = spawnScan(data)
			elif runner.poll() is not None and not os.path.isfile(resultFile):
				break  # the runner ended without a result (an error): reported below as no result
		time.sleep(SCAN_POLL_SECONDS)
	if not os.path.isfile(resultFile):
		print(f"mutation: no automatic result for {fp} within the wait limit", file=sys.stderr)
		markDelivered(noResult)
		summarize(root, agentId, fp, "no_result", waitSeconds=limits["mutation_wait_seconds"])
		return (f"mutation: the automatic scan gave no result within {limits['mutation_wait_seconds'] / 60:g} min. "
			"Write in your report that the mutation scan didn't finish (no survivors to judge, not a pass), "
			"then give your full report again.")
	result = qg_common.loadJson(resultFile)
	markDelivered(delivered)
	if result.get("sandbox_unavailable"):
		summarize(root, agentId, fp, "sandbox_unavailable")
		return ("mutation: not run, environment problem on this machine, not the code: "
			f"{result['sandbox_unavailable']}. Write in your report that the mutation scan didn't run because bwrap "
			"is unavailable, judge no mutants, then give your full report again.")
	return judgmentText(result, root, config, limits, agentId, fp)


STATUSES = ("caught", "timeout", "survived", "invalid", "unjudged")
JUDGE_INSTRUCTIONS = ("\nJudge each survivor: equivalent (no input can tell the difference; say why) or a test gap (a finding "
	"routed to QA, the mutant as its failure scenario). A failed baseline means the suite is red: report it; "
	"one that didn't run is an environment or config problem: report it as that. An unjudged mutant has no test result "
	"(it is not caught): report it as not verified, with its reason. "
	"Add them to your mutation table, then give your full report again.")


def scanSummary(result, counts):
	"""The first line of what the reviewer hears of a scan: runs, candidates and the counts per status."""
	return (f"mutation (automatic scan of the changed lines): {len(result['results'])} run of {result['candidates']} candidates; "
		f"caught {counts['caught']}, timeout {counts['timeout']}, survived {counts['survived']}, invalid {counts['invalid']}, "
		f"unjudged {counts['unjudged']}."
		+ (f" {result['reused']} kept from the previous scan (only test files changed since)." if result.get("reused") else ""))


def judgedGroups(results):
	"""(survivors, unjudged, counts per status) of a scan's results."""
	survivors = [m for m in results if m["status"] == "survived"]
	unjudged = [m for m in results if m["status"] == "unjudged"]
	return survivors, unjudged, {s: sum(1 for m in results if m["status"] == s) for s in STATUSES}


def deliveryText(result, groups, config, limits, unmeasured):
	"""The text of a scan with something to judge: the counts, the red baselines and survivors, the unjudged mutants, the
	notes (select fallbacks, languages enabled automatically, languages not measured) and what to do."""
	survivors, unjudged, counts = groups
	lines = [baselineLine(b) for b in result["baseline_failed"]]
	lines += [f"{m['file']}:{m['line']}  {m['op']}  (line: {m['original'].strip()[:120]})" for m in survivors]
	notes = ([f"note: {line}" for line in result.get("select_fallback") or []]
		+ [f"note: {qg_common.detectedNote(lang)}" for lang in config.get("detected") or []] + unmeasuredLines(unmeasured))
	return (scanSummary(result, counts) + "\n" + qg_common.truncate(lines, limits["survivor_max_chars"])
		+ unjudgedSection(unjudged, limits) + "".join("\n" + n for n in notes) + JUDGE_INSTRUCTIONS)


def judgmentText(result, root, config, limits, agentId, fp):
	"""What the reviewer hears of a finished scan (deliveryText, or the languages not measured alone when nothing is to be
	judged, or None), after writing the delivery summary."""
	groups = judgedGroups(result["results"])
	unmeasured = qg_common.unmeasuredChanges(root, qg_common.defaultBase(root), config)
	fields = {"counts": groups[2], "candidates": result["candidates"], "selectFallback": result.get("select_fallback") or [],
		"unmeasured": unmeasured}
	if not (groups[0] or groups[1] or result["baseline_failed"]):
		summarize(root, agentId, fp, "all_caught", **fields)
		return unmeasuredText(unmeasured)
	summarize(root, agentId, fp, "delivered", baselineFailed=len(result["baseline_failed"]), **fields)
	return deliveryText(result, groups, config, limits, unmeasured)


def unmeasuredLines(unmeasured):
	"""One line per language the change touched that has no usable test tool (qg_common.unmeasuredChanges), said once to the
	reviewer: `mutation: not measured: <lang>: <what> (<reason>); <consequence>`."""
	return [f"mutation: not measured: {lang}: mutation scan not run ({reason}); no mutant of this language was judged"
		for lang, reason in unmeasured.items()]


def unmeasuredText(unmeasured):
	"""What a review with nothing to judge still hears about a language it could not scan, or None when there is none."""
	if not unmeasured:
		return None
	return ("\n".join(unmeasuredLines(unmeasured)) + "\nWrite in your report that these languages were not measured (no mutants "
		"were judged for them, not a pass), then give your full report again.")


def unjudgedSection(unjudged, limits):
	"""The unjudged mutants for the reviewer, apart from the survivors: a title with the total, then one line each
	(file:line, operator, reason), cut at the same limit as the survivors' lines by the same function."""
	if not unjudged:
		return ""
	lines = [f"{m['file']}:{m['line']}  {m['op']}  ({m.get('reason')})" for m in unjudged]
	return (f"\nunjudged mutants (no test result, not caught): {len(unjudged)}\n"
		+ qg_common.truncate(lines, limits["survivor_max_chars"]))


def baselineLine(entry):
	if entry.get("not_started"):
		return f"baseline didn't run for {entry['lang']}: {entry['tail']}"
	return f"baseline failed for {entry['lang']} ({entry['reason']}): {entry['tail']}"


def markDelivered(path):
	with open(path, "w", encoding="utf-8") as f:
		f.write(str(clock.now().timestamp()))


def summarize(root, agentId, fp, status, **fields):
	"""The readable trace of one delivery point (module doc); never fails the hook."""
	try:
		work = hookonly.stateDir(root, "quality")
		os.makedirs(work, exist_ok=True)
		with open(os.path.join(work, f"mutation-{agentId}-{fp}.json"), "w", encoding="utf-8") as f:
			json.dump({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "agent_id": agentId, "fingerprint": fp,
				"status": status, **fields}, f)
	except OSError as error:
		print(f"mutation: summary not written ({error})", file=sys.stderr)


def onStop(data, root, config, limits, directory):
	qg_common.startDeadline("review_handback_seconds")
	with qg_common.waitWindow(root, data.get("agent_id"), "mutation scan", "review_handback_seconds"):
		reason = survivorReason(data, root, config, limits, directory)
	if reason:
		print(json.dumps({"decision": "block", "reason": reason}))


def onHandback(data, root, config, limits, directory):
	qg_common.startDeadline("review_handback_seconds")
	with qg_common.waitWindow(root, data.get("agent_id"), "mutation scan", "review_handback_seconds"):
		reason = survivorReason(data, root, config, limits, directory)
	if reason:
		print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
			"permissionDecisionReason": "mutation: hand-back held until the automatic scan is judged. " + reason}}))


def onMutateRequest(data, root, config, limits, directory):
	command = (data.get("tool_input") or {}).get("command") or ""
	try:
		words = shlex.split(command)
	except ValueError:
		return
	if not words or words[0] != "mutate-request":
		return

	def answer(text):
		print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
			"permissionDecisionReason": text}}))

	if data.get("agent_type") != AGENT:
		answer("mutate-request is only for the code reviewer.")
		return
	if len(words) != 2:
		answer("usage: mutate-request <spec.json>  (a JSON list of {\"file\", \"line\", \"find\", \"replace\"})")
		return
	try:
		specs = qg_common.loadJson(words[1])
		specs = specs.get("mutants", specs) if isinstance(specs, dict) else specs
		if not isinstance(specs, list):
			raise ValueError("not a list")
	except (OSError, ValueError) as error:
		answer(f"mutate-request: can't read {words[1]}: {error}")
		return
	agentId = data.get("agent_id")
	qg_common.startDeadline("mutate_request_seconds")
	try:
		with qg_common.waitWindow(root, agentId, "reviewer's mutants", "mutate_request_seconds"):
			results = runManual(root, config, limits, specs[:limits["manual_max"]])
	except qg_common.SandboxError as error:
		answer(f"mutate-request: not run, environment problem on this machine, not the code: {error}")
		return
	except qg_common.DeadlineReached as error:
		qg_common.deadlineNotice(root, "mutation", error)
		answer(f"mutate-request: didn't finish, {error}. Write in your report that your mutants weren't run "
			"(not caught, not survived); a smaller list may fit.")
		return
	with open(os.path.join(directory, f"manual-{agentId}.log"), "a", encoding="utf-8") as f:
		f.write("\n".join(results) + "\n")
	answer("mutate-request results (the hook ran your mutants; this denial is the answer, not an error):\n"
		+ "\n".join(results))


def runManual(root, config, limits, specs):
	"""One result line per spec, in order: rejected ones first sorted out, then per language one baseline
	(manualBaseline) and each mutant run as the scan runs it (runOne); then a line per language whose
	"select" couldn't be used."""
	protect = config.get("protect") or []
	results, byLang = [None] * len(specs), {}
	with tempfile.TemporaryDirectory(prefix="qg-manual-") as tmp:
		scratch = os.path.join(tmp, "repo")
		copyCheckout(root, scratch, config.get("scratch_exclude") or [])
		for index, spec in enumerate(specs):
			path = os.path.normpath(str(spec.get("file", "")))
			label = f"{path}:{spec.get('line')}  `{spec.get('find')}` -> `{spec.get('replace')}`"
			lang = qg_common.languageOf(path, config)
			if path.startswith("..") or os.path.isabs(path) or not lang or not os.path.isfile(os.path.join(scratch, path)):
				results[index] = f"{label}  -> rejected (not a source file of a configured language)"
				continue
			mutated, why = qg_mutate.applyManual(qg_common.readText(scratch, path), spec)
			if mutated is None:
				results[index] = f"{label}  -> rejected ({why})"
				continue
			byLang.setdefault(lang, []).append((index, label, {"file": path, "line": int(spec["line"])}, mutated))
		unmutated, notes = {}, []
		for lang, items in byLang.items():
			files = {}
			for _, _, mutant, _ in items:
				files.setdefault(mutant["file"], set()).add(mutant["line"])
			baseline = manualBaseline(scratch, root, config, lang, files, tmp, limits)
			notes += baseline["notes"]
			for index, label, mutant, mutated in items:
				results[index] = f"{label}  -> " + manualResult(scratch, root, lang, mutant, mutated, baseline, protect,
					unmutated)
	return results + notes


def manualResult(scratch, root, lang, mutant, mutated, baseline, protect, unmutated):
	"""The result of one manual mutant after its language's baseline (manualBaseline)."""
	if baseline["failed"]:
		return f"not run: {baseline['failed']}"
	if baseline["why"]:
		return f"not run: the {lang} suite fails without the mutant ({baseline['why']}): {baseline['tail']}"
	try:
		runOne(scratch, root, mutant, mutated, baseline["langConfig"], baseline["baseline"], protect, baseline["contexts"],
			unmutated)
	except qg_common.NotStarted as error:
		return f"not run: the mutant run didn't start: {error}"
	return mutant["status"] + (f" ({mutant['reason']})" if mutant["status"] == "unjudged" else "")


def manualBaseline(scratch, root, config, lang, files, tmp, limits):
	"""The unmutated scratch copy for one language's manual mutants (files: {path: lines}): with "select" the
	scan's context baseline over those lines (selectBaseline; unusable: a fallback note and the whole test
	command), else the whole test command. {"why" (what the baseline run says when it didn't pass, else None), "baseline" (the
	record, baselineRecord), "tail", "contexts", "langConfig", "notes", "failed": why the baseline never ran, or None}."""
	langConfig, protect = config["languages"][lang], config.get("protect") or []
	out = {"why": None, "baseline": None, "tail": "", "contexts": None, "langConfig": langConfig, "notes": [], "failed": None}
	sel = selectConfig(langConfig)
	if sel:
		contexts, ran, why = selectBaseline(scratch, root, langConfig, sel, files, tmp, limits, protect)
		if why is None:
			return {**out, "baseline": baselineRecord(ran, limits), "contexts": contexts}
		out["notes"].append("note: " + fallbackNote(lang, why))
		out["langConfig"] = langConfig = withoutSelect(langConfig)
	mapping = {"repo": root, "root": scratch}
	try:
		run = qg_common.runGranted(qg_common.expand(langConfig["test"], keepWorkers(root, scratch)),
			None, os.path.join(scratch, langConfig.get("cwd", "")), qg_common.commandEnv(langConfig, mapping),
			limits["coverage_timeout_seconds"], "test", writable=[scratch], readable=[root], protect=protect)
	except qg_common.NotStarted as error:
		return {**out, "failed": f"the {lang} test command didn't start: {error}; "
			+ qg_common.commandHint(config, lang, "test")}
	passed = run.outcome.verdict(qg_common.failedCodes(langConfig)) == qg_common.PASSED
	return {**out, "why": None if passed else qg_common.describeRun(run.outcome, langConfig, "failed_exit_codes"),
		"baseline": baselineRecord(timing(run.seconds, run.workers), limits), "tail": qg_common.lastLines(run.tail, 2)}


def onConfigError(data, root, error):
	"""The config doesn't load (module doc): the reviewer's hand-back held once (Stop: blocked once) with the
	error, a mutate-request answered with it; everything else only on stderr."""
	print(f"mutation: not run, config problem: {error}", file=sys.stderr)
	event, tool = data.get("hook_event_name"), data.get("tool_name")
	text = (f"mutation: not run, the quality-gate config doesn't load (environment or config, not the code): {error}. "
		"Write in your report that the mutation scan didn't run and why, judge no mutants, then give your full report again.")
	if event == "PreToolUse" and tool == "Bash" and sys.argv[1:] != ["start"]:
		command = ((data.get("tool_input") or {}).get("command") or "").strip()
		if command.startswith("mutate-request"):
			print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
				"permissionDecisionReason": f"mutate-request: not run: {error}"}}))
		return
	isHandback = event == "PreToolUse" and tool == "SubagentHandback" and sys.argv[1:] != ["start"]
	if data.get("agent_type") != AGENT or not (isHandback or event == "SubagentStop"):
		return
	marker = os.path.join(mutationDir(root), f"config-error-{data.get('agent_id') or 'unknown'}")
	if os.path.isfile(marker):
		return
	markDelivered(marker)
	if isHandback:
		print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
			"permissionDecisionReason": text}}))
	else:
		print(json.dumps({"decision": "block", "reason": text}))


def main():
	data = json.load(sys.stdin)
	if data.get("agent_type") != AGENT and data.get("hook_event_name") != "PreToolUse":
		return
	root = hookonly.gitRoot(data)
	if not root:
		return
	try:
		config, limits = qg_common.loadConfig(root)
	except qg_common.homeconfig.ConfigError as error:
		onConfigError(data, root, error)
		return
	if config is None:
		return
	qg_common.withoutUnmeasured(config)  # a language with no coverage or test command is not scanned, and the reviewer is told
	directory = mutationDir(root)
	event = data.get("hook_event_name")
	startMode = sys.argv[1:] == ["start"]
	if event == "SubagentStart" or (event == "PreToolUse" and startMode):
		if data.get("agent_type") == AGENT:
			removeStale(directory)
			onStart(data, root, config, limits, directory)
	elif event == "SubagentStop":
		onStop(data, root, config, limits, directory)
	elif event == "PreToolUse" and data.get("tool_name") == "SubagentHandback" and not startMode:
		if data.get("agent_type") == AGENT:
			onHandback(data, root, config, limits, directory)
	elif event == "PreToolUse" and data.get("tool_name") == "Bash":
		onMutateRequest(data, root, config, limits, directory)


if __name__ == "__main__":
	def onError(error):
		print(f"mutation error (not run): {error}", file=sys.stderr)
		sys.exit(0)

	import hookrun
	hookrun.run("mutation", main, onError)
	sys.exit(0)
