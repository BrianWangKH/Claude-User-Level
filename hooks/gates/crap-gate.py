#!/usr/bin/env python3
"""Quality gate on changed code: complexity, CRAP and unexecuted lines. No agent judgement.

Rules, only for functions and lines the change touches (qg_common: diff against the merge-base with the
integration branch, while merging the one the merge commit will have; test paths excluded). The CCN limit itself is
static-gate's (its rule `ccn`, the same ccn_max); a function already over ccn_max on the base (same qualified name) is not
CRAP-judged here, its growth is refused there. The CCN the CRAP formula reads is the generic engine's for every language
(qg_complexity.measure), so crap-gate and static-gate never give one function two numbers.
  2. CRAP = ccn^2 * (1 - cov)^3 + ccn > crap_max, cov = executed / executable lines of the function.
  3. A changed executable line no test runs -> delete it, or mark it (`# pragma: no cover -- <why>`,
     Go `// coverage:ignore <why>`; a marker on a line ending in `{` covers its block).
  4. New markers: a reason is required, at most marker_new_max per change.
  5. With coverage targets derived from the diff ({changed_dirs}, qg_common module doc), a changed file
     the coverage report doesn't hold at all is a finding: it was not measured, so it never passes as
     covered. A repo's own coverage command keeps its own reading (a file outside its --cov list is
     not checked for rules 2-3).
A language with no usable test tool (no coverage or test command, or a tool that is a bare name not on PATH: qg_common.withoutUnmeasured,
loadConfig's unmeasured) is not seen here at all: static-gate limits its CCN and says it was not measured (a wrong pin or a
malformed config still fails the load, as below). Rules 2-5 need coverage; the presentation class ("class" in plans/worker/<topic>.json, main checkout)
gets no evaluation here (its CCN is checked by static-gate).

Events:
- PreToolUse SubagentHandback of developer (hook-entry.py's `handback` entry, after report_check.py: a
  hand-back whose header is refused never starts the suite): the same check before the report leaves, failing -> deny the hand-back with the list. The gate runs before the report leaves: a block at Stop would come
  after the orchestrator already holds the report. The wait is taken out of its budget, at the Stop too
  (qg_common.waitWindow): a wait for the ledger (qg_common.workerGrant) inside it isn't the agent's time. On the
  commit path (no agent) the wait is bounded by what is left of commit_gate_seconds.
- SubagentStop of developer (hook-entry.py's `stop` entry, its first step), for a developer that ends without
  a hand-back: failing -> block with the list, so the same developer fixes it. Either way, after developer_blocks_max blocks it lets the developer stop and appends an
  ALERT to agent-guard, whose HOLD stops dispatches and commits until the planning session decides
  (`wt resume` / a user prompt lifts it). A last message with a line starting `NEEDS-TEST:` stops
  without a block: the orchestrator sends that to qa, and the commit check below still applies.
- PreToolUse Bash `git commit` in the main session (its own settings registration, `if: Bash(git *)`). First,
  read only: when the call is held by agent-guard (agent_guard.held: an ALERT pending or a HOLD) or refused by
  merge_commit_guard.check, it says nothing and runs nothing: hook-entry.py's `pre` entry denies that call, and
  the suite (up to hook_timeouts.commit_gate_seconds) would only delay the denial. Then, by what is staged:
  - source of a configured language (an implementation commit): the rules above, and the suite must
    pass (the coverage run's exit code): test-first.md wants the implementation commit green, and this
    makes it the hook's word, not the orchestrator's report. A red suite never blocks the developer
    itself (it may be reporting a wrong test); only the commit.
  - only test files (configured language, excluded paths), and the branch has no committed source
    and no committed tests since the base yet (test-first's first tests commit): the language's
    `test` command must end with an exit code its `red_expected_exit_codes` lists (the outcome's verdict, qg_common
    module doc: a kill, a timeout or any unlisted code is a finding, never the expected red), and
    not for a reason in its `red_invalid_patterns` (e.g. SyntaxError): new tests that pass without the
    implementation test nothing. A missing module or name (ImportError, Go "undefined:") is the expected
    red. Later test-only commits (review gaps, NEEDS-TEST, and test fixes before the implementation
    commit) get neither check: their tests may pass, and an unfinished implementation left in the
    working tree is the developer's, not theirs.
  - anything else (docs, or nothing staged as with `git commit <paths>`): the rules above.
  Failing -> deny the commit.
A passing result is cached per fingerprint of the working tree, so the second SubagentStop of a background
agent and the commit right after a passing developer don't rerun the suite. A result that didn't pass is reused
only while it is younger than the limit failed_result_reuse_seconds (check, reusedFailure: the hand-back, the stop
and the commit of one chain run the suite once; the message says when it was measured and until when it is reused);
after that the same tree is checked again, since a suite can fail for the machine's load alone. A coverage
run that didn't pass keeps its whole output in a file in the gate's state directory, named in the message, and a
red suite's message lists every failed test that output names (failureListing; the language's failed_test_pattern
and failed_count_pattern, checked when the config loads), saying so when the list can't be shown to be whole.
Config: qg_common.loadConfig, from the diff base, never the working tree. Without .claude/quality-gates.json
the languages detected from the tracked files run on their home profiles; nothing is checked only when
there is nothing to gate (no repo file, no detected language). Block messages say when a language was
enabled automatically and how to turn it off. Fails: closed on PreToolUse — any exception exits 2 with the
error (hookrun.py), which denies the commit or the hand-back; open at SubagentStop (stderr, the developer may
stop). A configured language with no syntax profile in qg_langs.json is a ConfigError naming it (qg_common.syntaxProfile),
raised in evaluate before any coverage run, so it travels the same path an unexpected error does: exit 2 on PreToolUse,
open at SubagentStop. Besides: a coverage
run that produces no report is a finding, naming the command's key and where its value comes from
(qg_common.commandHint); a machine or config problem the developer can't fix never counts as a developer
block (the developer may finish) and refuses the commit with a message, so the orchestrator stops for the
user: bwrap unavailable (qg_common.SandboxError), a gate command that never started (qg_common.NotStarted:
program missing or not executable; the message names the key), a config that doesn't load (a tool a
command needs is missing: homeconfig.ConfigError). At the first tests commit a test command that never
started, or exits with one of the language's red_invalid_exit_codes (pytest: usage error, no tests
collected), is refused too: the tests didn't run, so they can't be the expected red. A coverage run with no usable
result (killed, timed out, or an exit code the language doesn't list in failed_exit_codes) stays among the failing
runs but is worded as no test result, not a test failure: the commit is refused without sending it to a developer.
The suite is never run outside the sandbox.
"""
import contextlib
import json
import os
import re
import sys
import uuid
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import agent_guard
import clock
import hookonly
import merge_commit_guard
import qg_common
import qg_complexity

COMMIT = re.compile(r"\bgit\b[^|;&]*\bcommit\b")
MAIN_TYPES = {None, "claude"}
REASON_SUFFIX = re.compile(r"^[\s:\-–—]*(.*)$")
# The gate's files in its state directory, by prefix: a passing result per fingerprint, the newest non-passing one,
# the whole output of a coverage run that didn't pass, a developer's block count. removeStale sweeps them all.
RESULT_PREFIX, FAILED_PREFIX, OUTPUT_PREFIX, DEVELOPER_PREFIX = "result-", "failed-", "output-", "dev-"
SWEPT_PREFIXES = (RESULT_PREFIX, FAILED_PREFIX, OUTPUT_PREFIX, DEVELOPER_PREFIX)


def markerFindings(texts, changes, langs, limits):
	findings, count = [], 0
	for lang, files in changes.items():
		pattern = qg_common.syntaxProfile(langs, lang).get("marker")
		if not pattern:
			continue
		marker = re.compile(pattern)
		for path, lines in files.items():
			for number in sorted(lines):
				source = texts[path].splitlines()
				if number > len(source) or not (match := marker.search(source[number - 1])):
					continue
				count += 1
				if not REASON_SUFFIX.match(source[number - 1][match.end():]).group(1).strip():
					findings.append(f"{path}:{number}: exclusion marker without a reason")
	if count > limits["marker_new_max"]:
		findings.append(f"{count} new exclusion markers; at most {limits['marker_new_max']} per change")
	return findings


def checkedChanges(root, base, config):
	"""qg_common.sourceChanges since base. When base isn't in HEAD's history (while a merge is in progress) a language
	changed since the fork point but with no line of its own since base stays in, with no files, so evaluate still
	runs its coverage command (unless the topic is presentation class: no evaluation): the merge result is a new tree. Whether a red run refuses a commit
	is commitCheck's rule."""
	changes = qg_common.sourceChanges(root, base, config)
	fork = qg_common.forkPoint(root, base)
	if fork != base:
		for lang in qg_common.sourceChanges(root, fork, config):
			changes.setdefault(lang, {})
	return changes


def evaluate(root, config, limits):
	"""(findings, failing): quality findings, and the languages whose suite ran red (exit != 0 with a
	report). Only the commit check acts on failing."""
	failing = []
	langs = qg_common.loadLangs()
	base = qg_common.defaultBase(root)
	changes = checkedChanges(root, base, config)
	findings, texts = [], {}
	work = hookonly.stateDir(root, "quality")
	for lang, files in changes.items():
		langConfig, profile = config["languages"][lang], qg_common.syntaxProfile(langs, lang)
		now, current, olds, errors = measured(root, base, lang, files, langs)
		texts.update(now)
		findings += errors
		cover, unreported, red = coverageVerdict(root, config, limits, lang, work, files)
		findings += unreported
		failing += red
		for path, lines in files.items():
			fileCover = cover.get(path) if cover else None
			marked = qg_complexity.markedLines(texts[path], profile)
			judged = judgedFunctions(lines, current.get(path, []), olds.get(path, []), limits)
			findings += crapFindings(path, judged, fileCover, marked, limits)
			if fileCover is not None:
				missed = [n for n in lines if fileCover.get(n) == 0 and n not in marked]
				if missed:
					findings.append(f"{path}:{qg_common.ranges(missed)}: changed, never executed by a test; delete, or mark with a reason")
			elif cover is not None and qg_common.derivesTargets(langConfig):
				findings.append(unmeasured(config, lang, path))
	findings += markerFindings(texts, changes, langs, limits)
	return findings, failing


def measured(root, base, lang, files, langs):
	"""(texts, {path: functions} now, {path: functions} on the base, findings) of a language's changed files: the texts read,
	the functions qg_complexity.measure finds (the one CCN the CRAP formula reads), and a finding for a file that can't be
	parsed."""
	texts, current, olds, errors = {}, {}, {}, []
	for path in files:
		texts[path] = qg_common.readText(root, path)
		try:
			current.update(qg_complexity.measure(lang, {path: texts[path]}, langs))
		except (SyntaxError, RuntimeError) as error:
			errors.append(f"{path}: can't parse ({str(error)[:200]})")
		text = qg_common.baseText(root, base, path)
		if text is not None:
			try:
				olds.update(qg_complexity.measure(lang, {path: text}, langs))
			except (SyntaxError, RuntimeError):
				pass
	return texts, current, olds, errors


def judgedFunctions(lines, functions, olds, limits):
	"""The functions of a file a changed line touches that CRAP judges: not one already over ccn_max on the base (same
	qualified name), whose growth is the static gate's to refuse."""
	baseByName = {fn["name"]: fn for fn in olds}
	return [fn for fn in functions if any(fn["start"] <= n <= fn["end"] for n in lines)
		and not (fn["name"] in baseByName and baseByName[fn["name"]]["ccn"] > limits["ccn_max"])]


def crapFindings(path, functions, fileCover, marked, limits):
	"""Rule 2 for the functions CRAP judges: CRAP over crap_max, from the function's CCN and the executed share of its executable
	lines (none without a coverage report of the file)."""
	out = []
	for fn in functions if fileCover is not None else []:
		executable = [n for n in range(fn["start"], fn["end"] + 1) if n in fileCover and n not in marked]
		if not executable:
			continue
		cov = sum(1 for n in executable if fileCover[n] > 0) / len(executable)
		crap = fn["ccn"] ** 2 * (1 - cov) ** 3 + fn["ccn"]
		if crap > limits["crap_max"]:
			out.append(f"{fn['name']} ({path}:{fn['start']}): CRAP {crap:.0f} > {limits['crap_max']} (CCN {fn['ccn']}, "
				f"coverage {cov:.0%}); split it or delete untested branches")
	return out


def unmeasured(config, lang, path):
	"""Rule 5: a changed file the derived-target coverage report left out (e.g. the coverage config's omit,
	or skip_empty for a file without statements) counts as not covered, never as passing."""
	return (f"{path}: changed, but the coverage run reported nothing for it, so none of its lines count as "
		f"covered; check the coverage config's omit and skip_empty, or add the path to \"exclude\" in "
		f"{qg_common.CONFIG_FILE}; "
		+ qg_common.commandHint(config, lang, "coverage"))


def coverage(root, config, limits, lang, work, files, outputFile):
	"""(cover map or None, outcome, tail) of the language's coverage command over the changed files
	(files fill {changed_dirs}), its whole output written to outputFile; a NotStarted names the key."""
	try:
		cover, outcome, _, tail = qg_common.measureCoverage(root, lang, config["languages"][lang], work,
			limits["coverage_timeout_seconds"], protect=config.get("protect") or [], files=files, outputFile=outputFile)
	except qg_common.NotStarted as error:
		raise qg_common.NotStarted(f"coverage for {lang}: {error}; {qg_common.commandHint(config, lang, 'coverage')}") \
			from error
	return cover, outcome, tail


NO_RESULT_ENTRY = re.compile(r"^\S+: no test result \(")  # a failing entry written by noResultEntry


def noResultEntry(lang, why, outputFile):
	"""The failing entry of a coverage run with no usable result: said as that, and as not a test failure."""
	return f"{lang}: no test result ({why}); not a test failure\nfull output: {outputFile}"


def coverageVerdict(root, config, limits, lang, work, files):
	"""(cover map or None, findings, failing) of the language's coverage run. A run that didn't pass (no report, a red
	suite, or no usable result: killed, timed out, an unlisted exit code) keeps its whole output in a file of its own in work, named in the message (the message itself holds
	the tail or the test names only); a passing run's output is removed."""
	os.makedirs(work, exist_ok=True)
	outputFile = os.path.join(work, f"{OUTPUT_PREFIX}{lang}-{uuid.uuid4().hex}.log")
	cover, outcome, tail = coverage(root, config, limits, lang, work, files, outputFile)
	langConfig = config["languages"][lang]
	if cover is None:
		last = " | ".join(tail.strip().splitlines()[-3:])
		return None, [f"coverage for {lang} produced no report ({outcome.describe()}): {last[:300]}; full output: {outputFile}; "
			+ qg_common.commandHint(config, lang, "coverage")], []
	verdict = outcome.verdict(qg_common.failedCodes(langConfig))
	if verdict == qg_common.PASSED:
		with contextlib.suppress(FileNotFoundError):  # nothing to remove is what a pass leaves anyway
			os.remove(outputFile)
		return cover, [], []
	if verdict != qg_common.FAILED:
		return cover, [], [noResultEntry(lang, qg_common.describeRun(outcome, langConfig, "failed_exit_codes"), outputFile)]
	with open(outputFile, encoding="utf-8", errors="replace") as f:
		listing = failureListing(f.read(), langConfig, limits["reason_max_chars"])
	return cover, [], [f"{lang} ({outcome.describe()}): {listing}\nfull output: {outputFile}"]


def failedTests(output, langConfig):
	"""(names, counted) read from a test run's whole output with the language's patterns (home.json toolchains):
	every match of failed_test_pattern (its group 1) in order, and the sum of the numbers failed_count_pattern finds
	on the last line it matches (the runner's summary); counted is None without that pattern or such a line."""
	namePattern, countPattern = langConfig.get("failed_test_pattern"), langConfig.get("failed_count_pattern")
	names = re.findall(namePattern, output, re.MULTILINE) if namePattern else []
	counts = [re.findall(countPattern, line) for line in output.splitlines()] if countPattern else []
	stated = [found for found in counts if found]
	return names, sum(int(number) for number in stated[-1]) if stated else None


def failureListing(output, langConfig, limit):
	"""The failed tests of a run, for a message: every name the output holds (up to limit characters, the rest
	counted), under a first line that says whether the list is whole: it is only when the runner's own count agrees.
	Names that can't be read are said so; never a partial list passed off as the whole."""
	names, counted = failedTests(output, langConfig)
	if not names:
		return "the failed test names can't be read from the output"
	if counted is None:
		head = (f"{len(names)} failed test name(s) found; the output gives no count to check them against "
			"(the list may be incomplete)")
	elif counted != len(names):
		head = f"the output counts {counted} failure(s) but names {len(names)} (the list is incomplete)"
	else:
		head = f"all {counted} failed test(s)"
	return f"{head}:\n" + qg_common.truncate(names, limit)


def detectedNotes(config):
	"""One line per language enabled automatically (qg_common.detectedNote), for block messages."""
	return "".join("\n" + qg_common.detectedNote(lang) for lang in config.get("detected") or [])


def flowClass(root):
	"""The topic's class from plans/worker/<topic>.json, which handoff writes in the main checkout (the
	worktree is checked too). Topic = third part of the branch name."""
	branch = qg_common.git(root, "symbolic-ref", "-q", "--short", "HEAD", check=False).strip()
	parts = branch.split("/")
	if len(parts) != 3:
		return None
	common = qg_common.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False).strip()
	for checkout in (root, os.path.dirname(common) if common else None):
		if not checkout:
			continue
		try:
			return qg_common.loadJson(os.path.join(checkout, "plans", "worker", f"{parts[2]}.json")).get("class")
		except (OSError, ValueError):
			continue
	return None


def passes(findings, failing):
	"""Whether a result, stored or fresh, is a pass: no findings and no failing language."""
	return not findings and not failing


def clockTime(moment):
	"""An epoch moment as local time with its UTC offset (clock.isoOf), for a message."""
	return clock.isoOf(datetime.fromtimestamp(moment).astimezone())


def reusedFailure(failedFile, reuseSeconds, now):
	"""(findings, failing) of the non-passing result failedFile records, when it may stand in for a new evaluation:
	measured less than reuseSeconds before now (0: never). Each non-empty list gets a last line saying when it was
	measured and until when it is reused. None when there is nothing to reuse: no record, one that can't be read or
	has no usable time, one dated after now (the clock was set back), or one as old as reuseSeconds."""
	try:
		stored = qg_common.loadJson(failedFile)
	except (OSError, ValueError):  # no record, or a damaged one: the tree is evaluated
		return None
	measuredAt = stored.get("at") if isinstance(stored, dict) else None
	if isinstance(measuredAt, bool) or not isinstance(measuredAt, (int, float)) or not 0 <= now - measuredAt < reuseSeconds:
		return None
	findings, failing = stored.get("findings") or [], stored.get("failing") or []
	if passes(findings, failing):
		return None
	note = (f"(measured at {clockTime(measuredAt)} and not run again: a result that didn't pass is reused until "
		f"{clockTime(measuredAt + reuseSeconds)}, quality limit failed_result_reuse_seconds)")
	return [*findings, note] if findings else [], [*failing, note] if failing else []


def check(root, config, limits, work):
	"""(fingerprint, findings, failing). A pass is reused for the same fingerprint without limit (result-<fp>.json).
	A result that didn't pass is recorded in failed-<fp>.json (the newest per fingerprint) and reused only while it
	is younger than the limit failed_result_reuse_seconds (reusedFailure): the back-to-back checks of one event chain
	run the suite once, and after that the same tree is evaluated again, since a suite's result also depends on the
	machine's load and environment. A failure stored in result-<fp>.json is never read back."""
	base = qg_common.defaultBase(root)
	fp = qg_common.fingerprint(root, base)
	cacheFile, failedFile = (os.path.join(work, f"{prefix}{fp}.json") for prefix in (RESULT_PREFIX, FAILED_PREFIX))
	if os.path.isfile(cacheFile):
		cached = qg_common.loadJson(cacheFile)
		if passes(cached["findings"], cached.get("failing")):
			return fp, [], []
	reused = reusedFailure(failedFile, limits["failed_result_reuse_seconds"], clock.now().timestamp())
	if reused is not None:
		return fp, *reused
	findings, failing = ([], []) if flowClass(root) == "presentation" else evaluate(root, config, limits)
	os.makedirs(work, exist_ok=True)
	with open(cacheFile if passes(findings, failing) else failedFile, "w", encoding="utf-8") as f:
		json.dump({"findings": findings, "failing": failing, "at": clock.now().timestamp()}, f)
	return fp, findings, failing


def removeStale(work, days=7):
	limit = clock.now().timestamp() - days * 86400
	for name in os.listdir(work):
		path = os.path.join(work, name)
		try:
			if name.startswith(SWEPT_PREFIXES) and os.path.getmtime(path) < limit:
				os.remove(path)
		except OSError:
			pass


def instructions(limits):
	return ("How to fix: split the function, delete code no test needs, or mark a line that truly can't run "
		f"under tests (`# pragma: no cover -- <why>` / `// coverage:ignore <why>`, at most {limits['marker_new_max']} "
		"new markers). You don't write tests: if one is needed, end your report with a line "
		"`NEEDS-TEST: <what to test>` and stop.")


REPORT_STATUS = re.compile(r"^\W*(DONE|CHECKPOINT|BLOCKED)\b")


def firstLine(text):
	return next((line.strip() for line in (text or "").splitlines() if line.strip()), "")


def reportStatuses(data):
	"""The status a report starts with (agent-common Report: its first line), as a set. A hand-back's
	tool_input field names aren't documented, so each string field's first line counts; a Stop has
	last_assistant_message. A line inside the report body never counts."""
	if data.get("tool_name") == "SubagentHandback":
		texts = qg_common.handbackStrings(data)
	else:
		texts = [data.get("last_assistant_message") or ""]
	return {m.group(1) for text in texts if (m := REPORT_STATUS.match(firstLine(text)))}


def developerGate(data, root, config, limits, work, message):
	"""The block reason for a developer about to finish, or None to let it finish.

	A CHECKPOINT or BLOCKED report isn't checked: the work is unfinished on purpose (budget stop, or a
	problem only the orchestrator can route), the orchestrator handles it by feature-flow agents.md, and
	blocking would only burn the agent's remaining budget toward an ALERT hold. The commit check still runs."""
	agentId = data.get("agent_id") or "unknown"
	if any(line.strip().startswith("NEEDS-TEST:") for line in message.splitlines()):
		return None
	statuses = reportStatuses(data)
	if statuses and statuses <= {"CHECKPOINT", "BLOCKED"}:
		return None
	try:
		fp, findings, failing = check(root, config, limits, work)
	except (qg_common.SandboxError, qg_common.NotStarted) as error:
		print(f"crap-gate: not checked, environment problem: {error}; the commit check will stop the flow", file=sys.stderr)
		return None
	except qg_common.DeadlineReached as error:  # no pass file: the commit check runs it again
		qg_common.deadlineNotice(root, "crap-gate", error)
		return None
	if not findings:
		if not failing:
			with open(os.path.join(work, "pass"), "w", encoding="utf-8") as f:
				f.write(fp)
		return None
	stateFile = os.path.join(work, f"{DEVELOPER_PREFIX}{agentId}.json")
	state = qg_common.loadJson(stateFile) if os.path.isfile(stateFile) else {"blocks": 0}
	listing = qg_common.truncate(findings, limits["reason_max_chars"])
	if state["blocks"] < limits["developer_blocks_max"]:
		state["blocks"] += 1
		with open(stateFile, "w", encoding="utf-8") as f:
			json.dump(state, f)
		return (f"crap-gate (block {state['blocks']} of {limits['developer_blocks_max']}): the changed code breaks the quality "
			f"limits. Fix every item, re-run the tests, then finish again.\n{listing}\n{instructions(limits)}"
			+ detectedNotes(config))
	if state.get("alerted") != fp:
		guardDir = hookonly.stateDir(root, "agent-guard")
		os.makedirs(guardDir, exist_ok=True)
		with open(os.path.join(guardDir, "ALERT"), "a", encoding="utf-8") as f:
			f.write(f"crap-gate: developer ({agentId}) still fails after {limits['developer_blocks_max']} blocks; the planning "
				f"session decides (raise a limit, split, or send to qa): {' / '.join(findings)[:1500]}\n")
		state["alerted"] = fp
		with open(stateFile, "w", encoding="utf-8") as f:
			json.dump(state, f)
	return None


def onDeveloperStop(data, root, config, limits, work):
	with qg_common.waitWindow(root, data.get("agent_id"), "coverage run", "developer_gate_seconds"):
		reason = developerGate(data, root, config, limits, work, data.get("last_assistant_message") or "")
	if reason:
		print(json.dumps({"decision": "block", "reason": reason}))


def onDeveloperHandback(data, root, config, limits, work):
	with qg_common.waitWindow(root, data.get("agent_id"), "coverage run", "developer_gate_seconds"):
		reason = developerGate(data, root, config, limits, work, qg_common.handbackText(data))
	if reason:
		print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
			"permissionDecisionReason": reason + "\nThen hand back your full report again."}}))


def stagedPaths(root):
	return [p for p in qg_common.git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0") if p]


def isTest(path, config):
	return bool(qg_common.languageOf(path, config)) and qg_common.isExcluded(path, config["exclude"])


def committedSince(root, base):
	"""The paths HEAD's own commits changed: from where HEAD forked off base, which is base itself except while a
	merge is in progress, when the files the other side changed aren't HEAD's."""
	return [p for p in qg_common.git(root, "diff", "--name-only", "-z", f"{base}...HEAD").split("\0") if p]


def branchHasSource(root, config, base):
	"""Whether a commit since the base already holds source of a configured language."""
	return any(qg_common.isSource(p, config) for p in committedSince(root, base))


def isFirstTestsCommit(root, config, base):
	"""Whether nothing of a configured language, source or test, is committed since the base yet."""
	return not any(qg_common.isSource(p, config) or isTest(p, config) for p in committedSince(root, base))


def redFindings(root, config, limits, langs):
	"""Why the first tests commit isn't the expected red, per language; [] when it is (module doc)."""
	findings = []
	for lang in sorted(langs):
		langConfig = config["languages"][lang]
		mapping = {"repo": root, "root": root}
		try:
			result = qg_common.runGranted(langConfig["test"], mapping, os.path.join(root, langConfig.get("cwd", "")),
				qg_common.commandEnv(langConfig, mapping), limits["coverage_timeout_seconds"], "test", writable=[root],
				protect=config.get("protect") or [])
		except qg_common.NotStarted as error:
			findings.append(f"{lang}: the test command didn't start ({error}); {qg_common.commandHint(config, lang, 'test')}")
			continue
		outcome, tail = result.outcome, result.tail
		last = " | ".join(tail.strip().splitlines()[-3:])[:300]
		wrong = [pattern for pattern in langConfig.get("red_invalid_patterns") or [] if pattern in tail]
		verdict = outcome.verdict(langConfig.get("red_expected_exit_codes") or [])
		if verdict == qg_common.PASSED:
			findings.append(f"{lang}: the suite passes with the new tests and no implementation ({outcome.describe()}): "
				"they don't test the missing behaviour")
		elif verdict == qg_common.TIMED_OUT:
			findings.append(f"{lang}: the test run timed out")
		elif outcome.exitedWith(langConfig.get("red_invalid_exit_codes") or []):
			findings.append(f"{lang}: the tests didn't run ({outcome.describe()}, red_invalid_exit_codes): {last}; "
				+ qg_common.commandHint(config, lang, "test"))
		elif wrong:
			findings.append(f"{lang}: the tests fail for the wrong reason ({', '.join(wrong)}): {last}")
		elif verdict == qg_common.NO_RESULT:
			findings.append(f"{lang}: no test result: the tests ended with "
				f"{qg_common.describeRun(outcome, langConfig, 'red_expected_exit_codes')}, which is not an expected red "
				f"(red_expected_exit_codes): {last}")
	return findings


def deny(reason):
	print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
		"permissionDecisionReason": reason}}))


def deniedBefore(data):
	"""Whether hook-entry.py's `pre` entry denies this commit anyway (module doc): held by agent-guard, or a merge
	commit merge-commit-guard refuses. A check that fails here counts as not denied, so the gate still runs."""
	try:
		root = hookonly.gitRoot(data)
		return bool(root and agent_guard.held(data, root)) or merge_commit_guard.check(data) is not None
	except Exception as error:
		print(f"crap-gate: pre-check failed, gate runs ({error})", file=sys.stderr)
		return False


def onCommit(data, root, config, limits, work):
	try:
		commitCheck(root, config, limits, work)
	except qg_common.SandboxError as error:
		deny(f"crap-gate: commit refused, environment problem on this machine, not the code: {error}. The test "
			"suite never runs outside the sandbox. Stop and ask the user to fix bwrap (`bwrap --ro-bind / / "
			"--unshare-net true` in their terminal shows the error); don't change the code for this.")
	except qg_common.NotStarted as error:
		deny(f"crap-gate: commit refused, a gate command never started (environment or config, not the code): "
			f"{error}. Stop and ask the user to install the tool or change the command; don't change the code for this.")
	except qg_common.DeadlineReached as error:
		qg_common.deadlineNotice(root, "crap-gate", error)
		deny(f"crap-gate: commit refused, the check didn't finish: {error}. Stop and report it; the user decides "
			"(a longer deadline in config/local.json quality.hook_timeouts, or a faster suite).")


def onConfigError(handler, error):
	"""The quality-gate config doesn't load (a tool a command needs is missing): refuse a commit, let a
	developer finish (module doc)."""
	if handler is onCommit:
		deny(f"crap-gate: commit refused, the quality-gate config doesn't load (environment or config, not the "
			f"code): {error}. Stop and ask the user; don't change the code for this.")
	else:
		print(f"crap-gate: not checked, config problem: {error}; the commit check will stop the flow", file=sys.stderr)


def failingRefusal(failing):
	"""The refusal of an implementation commit whose coverage run didn't pass, worded by the verdict of each run: a red
	suite goes to a developer; a run with no usable result (noResultEntry) is no test failure, so it doesn't."""
	red = [entry for entry in failing if not NO_RESULT_ENTRY.match(entry)]
	none = [entry for entry in failing if NO_RESULT_ENTRY.match(entry)]
	parts = []
	if red:
		parts.append("crap-gate: commit refused, the test suite fails: " + "; ".join(red)
			+ "\nAn implementation commit must leave the suite green (test-first.md). Send the failures to a "
			"fresh developer (verbatim), or a test the plan shows is wrong to qa.")
	if none:
		parts.append("crap-gate: commit refused, no test result: " + "; ".join(none)
			+ "\nThe suite gave no result (killed, timed out, or an exit code its language doesn't list as a failure), "
			"so this is not a test failure: don't send this to a developer to change code. Stop and report it; the user decides.")
	return "\n".join(parts)


def commitCheck(root, config, limits, work):
	staged = stagedPaths(root)
	source = [p for p in staged if qg_common.isSource(p, config)]
	base = qg_common.defaultBase(root)
	if staged and not source:
		tests = [p for p in staged if isTest(p, config)]
		if tests and isFirstTestsCommit(root, config, base):
			findings = redFindings(root, config, limits, {qg_common.languageOf(p, config) for p in tests})
			if findings:
				deny("crap-gate: commit refused, the first tests commit must fail only because the implementation "
					"is missing:\n" + qg_common.truncate(findings, limits["reason_max_chars"])
					+ "\nSend this to a fresh qa (verbatim) and commit its corrected tests.")
			return
		if tests:
			return
	passFile = os.path.join(work, "pass")
	if os.path.isfile(passFile):
		with open(passFile, encoding="utf-8") as f:
			if f.read().strip() == qg_common.fingerprint(root, base):
				return
	_, findings, failing = check(root, config, limits, work)
	if findings:
		deny("crap-gate: commit refused, the changed code breaks the quality limits:\n"
			+ qg_common.truncate(findings, limits["reason_max_chars"])
			+ "\nSend the items to a fresh developer (verbatim); a needed test goes to qa first." + detectedNotes(config))
	elif source and failing:
		deny(failingRefusal(failing))


def handlerFor(data):
	"""The function for this hook input, or None when crap-gate has nothing to do with it."""
	event = data.get("hook_event_name")
	if event == "SubagentStop" and data.get("agent_type") == "developer":
		return onDeveloperStop
	if event == "PreToolUse" and data.get("agent_type") == "developer" and data.get("tool_name") == "SubagentHandback":
		return onDeveloperHandback
	if event == "PreToolUse" and data.get("agent_type") in MAIN_TYPES and not data.get("agent_id") \
			and data.get("tool_name") == "Bash" and COMMIT.search((data.get("tool_input") or {}).get("command") or ""):
		return onCommit
	return None


def main():
	data = json.load(sys.stdin)
	root = hookonly.gitRoot(data)
	handler = handlerFor(data)
	if not root or handler is None:
		return
	if handler is onCommit and deniedBefore(data):
		return
	try:
		config, limits = qg_common.loadConfig(root)
	except qg_common.homeconfig.ConfigError as error:
		onConfigError(handler, error)
		return
	if config is None:
		return
	qg_common.withoutUnmeasured(config)  # a language with no coverage or test command is the static gate's alone
	work = hookonly.stateDir(root, "quality")
	os.makedirs(work, exist_ok=True)
	qg_common.startDeadline("commit_gate_seconds" if handler is onCommit else "developer_gate_seconds")
	removeStale(work)
	handler(data, root, config, limits, work)


if __name__ == "__main__":
	def onError(error):
		print(f"crap-gate error (not checked): {error}", file=sys.stderr)
		sys.exit(0)

	import hookrun
	hookrun.run("crap-gate", main, onError)
	sys.exit(0)
