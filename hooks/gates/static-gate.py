#!/usr/bin/env python3
"""PreToolUse(SubagentHandback, Bash git commit) and SubagentStop [developer, qa; the main session's commit]: a changed
function keeps within the shape limits (lines, parameters, nesting depth) and the CCN limit, judged in seconds before crap-gate.

Rules (qg_shape): only functions a changed line touches; a new function meets every limit, one already over a limit
on the diff base (same qualified name) may not grow on that metric. One generic engine for every language of
qg_langs.json (no toolchain, no suite); test paths are checked too, only the repo's own `exclude` and a
`"languages": {"<lang>": false}` entry (both from the repo's gate config at the diff base, never the working tree) leave files out. The file WMC (the
sum of CCN per changed file) is recorded in the result file and never blocks; the class WMC (class_wmc, per class) is judged by the `wmc` rule. The loop is driven by
qg_shape.FUNCTION_RULES and qg_shape.DIFF_RULES, so adding a rule doesn't touch this file. Rule ids:
function_lines, params, nesting, ccn (per function), wmc (per class), duplicate_block and dup_marker (qg_dup: a copied block a change adds),
unused_import (qg_imports: an import a change adds that the file never uses), and measure (a file the engine can't read).
Events: a developer or qa hand-back (hook-entry.py's `handback` entry, before crap-gate) and stop (`stop` entry): a
finding blocks, up to quality.developer_blocks_max blocks per agent id (hand-backs and stops share the count), then
one ALERT line in agent-guard's state (its HOLD) and the agent may finish. A CHECKPOINT or BLOCKED report and a
`NEEDS-TEST:` line are not checked. The commit of the main session (its own settings registration) is always
checked: findings deny it, no counter.
`static-gate.py --check <dir>` (run by hand, no hook input, no CLAUDE_PROJECT_DIR): the same evaluation and the commit
refusal's text for the checkout holding <dir>; exit 1 for findings, a config problem, the deadline or a directory that is
no checkout, 0 when clean or nothing to check, 2 usage; no state file, block counter or ALERT.
Reads: the hook input (stdin JSON); the diff against the base (qg_common.changedLines), its texts, the repo's
gate config at the base; home.json quality limits.
Writes: .hook-only/static-gate/<id>.json per evaluating run (kind static-gate-run) and blocks-<agent id>.json
(kind static-gate-blocks) through statefile; one ALERT line in agent-guard's state after the block limit.
Output: PreToolUse deny (hand-back, commit) or SubagentStop block with the findings and the engine's name; nothing
when the change passes.
Fails: closed on PreToolUse — any exception exits 2 with the error (hookrun.py), a limit that isn't a positive
integer or a local mode without a diff base denies the commit; a deadline (quality.hook_timeouts.static_gate_seconds)
denies the commit ("didn't finish, not a pass"). Open at SubagentStop and on a hand-back for those two causes: a
stderr note, the agent may finish (the commit check stops the flow); an exception at SubagentStop warns once.
"""
import argparse
import collections
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import clock  # noqa: E402
import homeconfig  # noqa: E402
import hookio  # noqa: E402
import hookonly  # noqa: E402
import hookrun  # noqa: E402
import qg_common  # noqa: E402
import report_header  # noqa: E402
import qg_shape  # noqa: E402
import qg_static  # noqa: E402
import statefile  # noqa: E402

NAME = "static-gate"
ENGINE = "generic"
RUN_KIND, BLOCKS_KIND = "static-gate-run", "static-gate-blocks"
DEADLINE_KEY = "static_gate_seconds"
PID_DIGITS = 7  # Linux pid_max is 2**22 = 4194304
# The same decision as crap-gate.py's COMMIT and MAIN_TYPES, duplicated because that entry point can't be imported (H1).
COMMIT = re.compile(r"\bgit\b[^|;&]*\bcommit\b")
MAIN_TYPES = {None, "claude"}
CHECKED_AGENTS = ("developer", "qa")  # the same list as the static-gate steps of hook_entries.py
REPORT_STATUSES = {"DONE", "CHECKPOINT", "BLOCKED"}
UNFINISHED_STATUSES = {"CHECKPOINT", "BLOCKED"}  # unfinished on purpose: blocking would only burn the agent's budget
GENERIC_HINT = "Fix every item listed above."  # a rule id that qg_shape.RULE_HINTS does not know
LANGUAGE_HINT = "A language can be turned off with \"languages\": {{\"<lang>\": false}} in {config}."


def isCommit(data):
	"""A git commit Bash call of the main session (the same rule as crap-gate.py's handlerFor)."""
	command = (data.get("tool_input") or {}).get("command") or ""
	return data.get("tool_name") == "Bash" and data.get("agent_type") in MAIN_TYPES and not data.get("agent_id") \
		and bool(COMMIT.search(command))


def eventKind(data):
	"""commit, handback or stop for the calls this gate checks, else None."""
	event, agent = data.get("hook_event_name"), data.get("agent_type")
	if event == "SubagentStop" and agent in CHECKED_AGENTS:
		return "stop"
	if event != "PreToolUse":
		return None
	if data.get("tool_name") == "SubagentHandback" and agent in CHECKED_AGENTS:
		return "handback"
	return "commit" if isCommit(data) else None


def reportStatus(text):
	"""The report's status word: its STATUS header, else its first word (a bare `DONE` / `CHECKPOINT` opening is accepted)."""
	status = report_header.value(text, "STATUS")
	if status:
		return status
	words = re.findall(r"\w+", next((line for line in text.splitlines() if line.strip()), ""))
	return words[0] if words else ""


def isUnfinished(data, kind):
	"""A report that isn't a finished hand-back (a NEEDS-TEST line, or only CHECKPOINT / BLOCKED): not checked."""
	if kind == "handback":
		texts = qg_common.handbackStrings(data)
	else:
		texts = [data.get("last_assistant_message") or ""]
	if any(line.strip().startswith("NEEDS-TEST:") for text in texts for line in text.splitlines()):
		return True
	statuses = {reportStatus(text) for text in texts} & REPORT_STATUSES
	return bool(statuses) and statuses <= UNFINISHED_STATUSES


def changedSources(root, base, config, langs):
	"""{language: {path: changed lines}} of the changed files with a profile, not excluded by the repo, not switched off."""
	return qg_static.sourceChanges(qg_common.changedLines(root, base), config, langs,
		lambda path: os.path.isfile(os.path.join(root, path)))


def stopIfLate():
	left = qg_common.remaining()
	if left is not None and left <= 0:
		raise qg_common.deadlineError(NAME)


class RunCut(qg_common.DeadlineReached):
	"""The deadline ended a run that had started evaluating; run holds what was found so far."""

	def __init__(self, message, run):
		super().__init__(message)
		self.run = run


def evaluate(root):
	"""{tree, findings, wmc, limits} of the working tree against the diff base, or None when there is nothing to check
	(PR mode without a base, no changed file of a profile). ConfigError for a local mode without a base or a bad limit;
	RunCut when the deadline ends the measuring."""
	base = qg_common.diffBase(root)
	if base is None:
		return None
	config = qg_common.committedJson(root, qg_common.CONFIG_FILE) or {}
	limits = {**homeconfig.load("quality"), **qg_common.repoLimits(config.get("limits"))}
	qg_shape.checkLimits(limits)
	langs = qg_common.loadLangs()
	changes = changedSources(root, base, config, langs)
	if not changes:
		return None
	run = {"tree": qg_common.fingerprint(root, base), "findings": [], "wmc": {}, "class_wmc": {}, "limits": limits,
		"unmeasured": {lang: reason for lang in changes if (reason := qg_common.unmeasuredReason(config, lang))}}
	context = {"texts": {}, "changes": changes, "base": base, "limits": limits, "langs": langs, "root": root,
		"exclude": config.get("exclude") or []}
	context.update(unmeasuredLimits(run))
	try:  # the deadline is checked between files, so a run cut short keeps what it found
		qg_static.evaluate(run, context, lambda path: qg_common.readText(root, path),
			lambda path: qg_common.baseText(root, base, path), stopIfLate)
	except qg_common.DeadlineReached as error:
		raise RunCut(str(error), run) from error
	return run


def unmeasuredLimits(run):
	"""The evaluation context's per-language CCN limit and note for the unmeasured languages of the run (empty for none), and
	run["unmeasured_ccn"], the limit: the lower of ccn_max and CRAP's limit at zero coverage (qg_common.zeroCoverageCcn of
	crap_max). ConfigError for a crap_max that isn't an integer of 2 or more, as for a bad ccn_max."""
	if not run["unmeasured"]:
		return {}
	limits = run["limits"]
	strict = run["unmeasured_ccn"] = min(limits["ccn_max"], qg_common.zeroCoverageCcn(limits["crap_max"]))
	return {"language_limits": {lang: {"ccn_max": strict} for lang in run["unmeasured"]},
		"language_notes": {lang: f" (limit {strict}: {lang} is not measured, so CRAP at no coverage stands in, crap_max "
			f"{limits['crap_max']})" for lang in run["unmeasured"]}}


def noticeText(run):
	"""One line per unmeasured language: `<gate>: not measured: <lang>: <what> (<reason>); <consequence>`; "" for none."""
	return "\n".join(f"{NAME}: not measured: {lang}: coverage, CRAP and mutation ({reason}); static CCN limit "
		f"{run['unmeasured_ccn']} stands in for CRAP" for lang, reason in (run.get("unmeasured") or {}).items())


def noticeOutput(kind, run):
	"""What a pass says about unmeasured languages, or None: the person's terminal always, the agent (PreToolUse context) on
	a hand-back and a commit; a SubagentStop has no context field."""
	if not run.get("unmeasured"):
		return None
	text = noticeText(run)
	out = hookio.warnUser(text)
	return out if kind == "stop" else {**out, **hookio.context("PreToolUse", text)}


def ruleIds(run):
	"""The distinct rule ids of run's findings: those qg_shape.RULE_HINTS lists in its order, then any other as first seen."""
	seen = list(dict.fromkeys(f["rule"] for f in run["findings"]))
	return [rule for rule in qg_shape.RULE_HINTS if rule in seen] + [rule for rule in seen if rule not in qg_shape.RULE_HINTS]


def rulesText(run):
	return f"the changed code breaks the static rules ({', '.join(ruleIds(run))})"


def hintLines(run):
	"""One line per distinct hint of the rules present (the three shape rules share theirs)."""
	return "\n".join(dict.fromkeys(qg_shape.RULE_HINTS.get(rule, GENERIC_HINT) for rule in ruleIds(run)))


def commitText(run):
	"""The refusal text of a commit: the one text the hook's commit denial and `--check` both print."""
	return reasonText(f"commit refused, {rulesText(run)}:", run)


def reasonText(lead, run):
	listing = qg_common.truncate([f["text"] for f in run["findings"]], run["limits"]["reason_max_chars"])
	notice = noticeText(run)
	return ((notice + "\n" if notice else "") + f"{NAME}: {lead}\n{NAME} (engine: {ENGINE})\n{listing}\n{hintLines(run)}\n"
		+ LANGUAGE_HINT.format(config=qg_common.CONFIG_FILE))


def raiseAlert(root, data, run, maximum):
	guardDir = hookonly.stateDir(root, "agent-guard")
	os.makedirs(guardDir, exist_ok=True)
	texts = " / ".join(f["text"] for f in run["findings"])
	with open(os.path.join(guardDir, "ALERT"), "a", encoding="utf-8") as f:
		f.write(f"{NAME}: {data.get('agent_type')} ({data.get('agent_id')}) still fails after {maximum} blocks; the planning "
			f"session decides (raise a limit, split, or send to qa): {texts[:run['limits']['reason_max_chars']]}\n")


def blockOrAlert(root, data, run):
	"""(outcome, lead of the block reason or None): the agent's block counter, shared by its hand-backs and stops."""
	agentId = data.get("agent_id") or "unknown"
	state = statefile.read(root, BLOCKS_KIND, agentId) or {"schema": 1, "blocks": 0, "alerted": None}
	maximum = run["limits"]["developer_blocks_max"]
	if state["blocks"] < maximum:
		state["blocks"] += 1
		statefile.write(root, BLOCKS_KIND, state, agentId)
		return "block", f"block {state['blocks']} of {maximum}: {rulesText(run)}. Fix every item, then finish again."
	if state["alerted"] != run["tree"]:
		raiseAlert(root, data, run, maximum)
		state["alerted"] = run["tree"]
		statefile.write(root, BLOCKS_KIND, state, agentId)
	return "alert", None


def decide(root, data, kind, run):
	"""(outcome, output) of a finished evaluation."""
	if not run["findings"]:
		return "pass", noticeOutput(kind, run)
	if kind == "commit":
		return "deny", hookio.refuse("PreToolUse", commitText(run))
	outcome, lead = blockOrAlert(root, data, run)
	if lead is None:
		return outcome, noticeOutput(kind, run)
	if kind == "handback":
		return outcome, hookio.refuse("PreToolUse", reasonText(lead, run) + "\nThen hand back your full report again.")
	return outcome, hookio.refuse("SubagentStop", reasonText(lead, run))


def runId():
	"""Local time to the second, then the pid zero-padded so the file names sort in run order within a second."""
	stamp = clock.isoNow()[:19].replace("-", "").replace(":", "")  # e.g. 20250101T103000
	return f"{stamp}-{os.getpid():0{PID_DIGITS}d}"


def record(root, data, kind, run, outcome, started):
	"""The result file of this run; a write that fails never blocks (E8: shown once)."""
	counts = collections.Counter(f["rule"] for f in run["findings"])
	result = {"schema": 1, "name": NAME, "event": kind, "agent_type": data.get("agent_type"), "tree": run["tree"],
		"started_at": started, "ended_at": clock.isoNow(), "outcome": outcome, "findings": dict(counts), "engine": ENGINE,
		"wmc": run["wmc"], "class_wmc": run.get("class_wmc", {}), "unmeasured": run["unmeasured"]}
	try:
		statefile.write(root, RUN_KIND, result, runId())
	except OSError as error:
		warning = hookio.recordFailure(NAME, error, data)
		if warning:
			print(warning["systemMessage"], file=sys.stderr)


def uncheckedText(reason, error):
	"""What a commit's denial and `--check` say when the check couldn't finish."""
	return f"{NAME}: commit refused, {reason}: {error}. Stop and report it; don't change the code for this."


def refuseUnchecked(root, kind, error, reason):
	"""The check couldn't finish (a config problem or the deadline): a commit is denied naming the cause, a hand-back
	or stop passes with a note on stderr (the commit check stops the flow)."""
	if kind == "commit":
		print(json.dumps(hookio.refuse("PreToolUse", uncheckedText(reason, error))))
	else:
		print(f"{NAME}: not checked, {reason}: {error}; the commit check will stop the flow", file=sys.stderr)


def onDeadline(root, data, kind, error, started):
	"""The deadline ran out: a run that had started evaluating leaves an `error` result with the counts so far (the
	deadline is tuned from these files); the commit is denied, a hand-back or stop passes with a notice."""
	qg_common.deadlineNotice(root, NAME, error)
	if isinstance(error, RunCut):
		record(root, data, kind, error.run, "error", started)
	refuseUnchecked(root, kind, error, "the check didn't finish")


def run():
	hook = hookio.read()
	data = hook.data
	kind = eventKind(data)
	if kind is None or (kind != "commit" and isUnfinished(data, kind)):
		return
	root = hook.root()
	qg_common.startDeadline(DEADLINE_KEY)
	started = clock.isoNow()
	try:
		result = evaluate(root)
	except homeconfig.ConfigError as error:
		return refuseUnchecked(root, kind, error, "config problem")
	except qg_common.DeadlineReached as error:
		return onDeadline(root, data, kind, error, started)
	if result is None:
		return
	outcome, output = decide(root, data, kind, result)
	record(root, data, kind, result, outcome, started)
	if output:
		print(json.dumps(output, ensure_ascii=False))


def onError(error):
	"""An exception off PreToolUse (hookrun.py): the person is told once, the agent goes ahead."""
	warning = hookio.recordFailure(NAME, error, {})
	if warning:
		print(json.dumps(warning, ensure_ascii=False))


def checkRoot(directory):
	"""The git top level of directory (made absolute first, so a name starting with - is a path, never a git option);
	ValueError naming why not."""
	path = os.path.realpath(directory)
	if not os.path.isdir(path):
		raise ValueError(f"{directory}: not a directory")
	try:
		return qg_common.git(path, "rev-parse", "--show-toplevel").strip()
	except subprocess.CalledProcessError as error:
		raise ValueError(f"{directory}: not a git checkout") from error


def checkEntry(argv):
	"""Exit code of `static-gate.py --check <dir>`: the same evaluation and text as a commit check, for the checkout
	holding dir, run by hand. 1 for findings, a config problem, the deadline or a directory that is no checkout; 0 when it
	passes or there is nothing to check; 2 for a wrong command line. Writes no state, no counter, no ALERT."""
	parser = argparse.ArgumentParser(prog=NAME, description="Run the static rules on a checkout's change, as the commit check does.")
	parser.add_argument("--check", required=True, metavar="DIR", help="a directory of the checkout to check")
	args = parser.parse_args(argv)
	try:
		root = checkRoot(args.check)
	except ValueError as error:
		print(f"{NAME}: {error}", file=sys.stderr)
		return 1
	qg_common.startDeadline(DEADLINE_KEY)
	try:
		result = evaluate(root)
	except homeconfig.ConfigError as error:
		print(uncheckedText("config problem", error), file=sys.stderr)
		return 1
	except qg_common.DeadlineReached as error:
		print(uncheckedText("the check didn't finish", error), file=sys.stderr)
		return 1
	if result is None or not result["findings"]:
		if result is not None and result["unmeasured"]:
			print(noticeText(result))
		print(f"{NAME}: " + ("nothing to check" if result is None else "no findings"), file=sys.stderr)
		return 0
	print(commitText(result))
	return 1


def main():
	if len(sys.argv) > 1:
		sys.exit(checkEntry(sys.argv[1:]))
	hookrun.run(NAME, run, onError)


if __name__ == "__main__":
	main()
