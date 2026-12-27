#!/usr/bin/env python3
"""Real-data checks invoked by the driver verify gate.

Kind: flow — runs the approved real-data checks in the gate sandbox.

Usage: verify.py <worktree> <topic> <run>   (tool entry point configured by driver_verify_command)
The checks come from <main>/plans/verify/<topic>.json, which the planning session writes at hand-off
(skills/repo-plan/handoff.md; template ~/.claude/templates/verify.json). It sits in the main checkout,
where the worker can't write, so the worker can't loosen its own acceptance test. No spec: nothing to do.

Tests run on fixtures; what they can't show is the branch's behaviour on the real data, which lives
in the main checkout the worker can't read. So: copy the spec's data_paths of <main>/<data> into a
scratch DATA_ROOT, then run every check's command from the worktree in the sandbox
(qg_common.runCommand: bwrap, no network, the worktree read-only, only the scratch writable), and judge
it from the command result:
  - "exit": the expected exit code (default 0); the check is ok only when the run exited with it (a timeout, or a run
    with no usable result, is never ok and says why)
  - "output_contains": strings the output tail must contain (an error message, a summary line)
  - "repeat_same": globs under the scratch DATA_ROOT; the command runs twice and every matching file
    must have the same sha256 both times (deterministic output)
  - "unchanged": globs under the scratch DATA_ROOT that must list and hash the same before and after
    (an error path that must not write); globs matching no file fail the check, as for "repeat_same"
    (a mistyped glob would otherwise check nothing and pass)
"files" in the spec are written into {tmp} first (a broken config copy, a small script). Placeholders
in "run", "output_contains", "env" and "files": {repo} the worktree, {data} the scratch DATA_ROOT, {tmp} a
scratch dir; {{ and }} are one literal brace, and any other brace fails the whole spec before anything is copied or
run, naming every such string (verify_spec.fillSpec: a mistyped placeholder never runs a wrong command).
DATA_ROOT is always set to {data}. A value judgement the command can't make stays out of the spec.

Result: <worktree>/.hook-only/runs/verify-<run>.json {"passed", "checks": [{"name", "ok", "why",
"exit" (what the run's outcome says: "exit 0", "timed out", ...), "tail"}]}; the driver reads it.
The scratch copy is removed afterwards; nothing touches <main>/<data>. Fails closed: an unreadable
spec, one that can't be filled, a missing data path or no sandbox is a failed result with its "error", never a pass
and never a traceback without a result; a check whose command never
starts (qg_common.NotStarted, on either of its two runs) fails, whatever exit it expects. The repo's "protect" entries come from the
committed quality-gates.json alone (no languages, so no tool has to resolve).
"""
import glob
import hashlib
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/, scripts/ and the hooks/ role directories on sys.path)
import qg_common  # noqa: E402
import homeconfig  # noqa: E402
from verify_spec import copyData, fill, fillSpec  # noqa: E402  (scripts/: shared with the planning session's dry run)


RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")  # the driver's run ids are hex strings (secrets.token_hex)


def runIdOf(text):
	"""The run id argument: a name with no path separator and no dots, so it can only name a file in the run directory."""
	if not RUN_ID.fullmatch(text):
		raise ValueError(f"run id {text!r} is not a plain name (letters, digits, - and _)")
	return text


def specPath(mainDir, topic):
	return os.path.join(mainDir, "plans", "verify", f"{topic}.json")


def hashes(root, patterns):
	"""{relative path: sha256} of the files under root matching any pattern."""
	out = {}
	for pattern in patterns:
		for path in sorted(glob.glob(os.path.join(root, pattern), recursive=True)):
			if os.path.isfile(path):
				with open(path, "rb") as f:
					out[os.path.relpath(path, root)] = hashlib.sha256(f.read()).hexdigest()
	return out


def runCheck(check, worktree, env, mapping, protect, defaultTimeout):
	argv = fill(check["run"], mapping, "run")
	timeout = int(check.get("timeout_seconds", defaultTimeout))

	def once():
		return qg_common.runCommand(argv, worktree, env, timeout, writable=[mapping["data"], mapping["tmp"]],
			readable=[worktree], protect=protect)

	def failedToStart(error):  # either run
		return {"name": check.get("name", " ".join(argv)[:60]), "ok": False, "why": f"the command didn't start: {error}",
			"exit": None, "tail": ""}

	before = hashes(mapping["data"], check.get("unchanged") or [])
	try:
		run = once()
	except qg_common.NotStarted as error:
		return failedToStart(error)
	outcome, tail = run.outcome, run.tail
	first = hashes(mapping["data"], check.get("repeat_same") or [])
	why = []
	if outcome.verdict([]) == qg_common.TIMED_OUT:
		why.append(f"timed out after {timeout} s")
	elif not outcome.exitedWith([int(check.get("exit", 0))]):
		why.append(f"{outcome.describe()}, expected {check.get('exit', 0)}")
	why += [f"output lacks {s!r}" for s in fill(check.get("output_contains") or [], mapping, "output_contains") if s not in tail]
	if check.get("unchanged"):
		if not before:
			why.append("no file matches " + ", ".join(check["unchanged"]))
		elif hashes(mapping["data"], check["unchanged"]) != before:
			why.append("files under " + ", ".join(check["unchanged"]) + " changed")
	if check.get("repeat_same"):
		if not first:
			why.append("no file matches " + ", ".join(check["repeat_same"]))
		else:
			try:
				again = once()
			except qg_common.NotStarted as error:
				return failedToStart(error)
			second = hashes(mapping["data"], check["repeat_same"])
			changed = sorted(p for p in set(first) | set(second) if first.get(p) != second.get(p))
			if again.outcome.describe() != outcome.describe():
				why.append(f"second run {again.outcome.describe()}, first {outcome.describe()}")
			if changed:
				why.append("differs between two runs: " + ", ".join(changed[:5]))
	return {"name": check.get("name", " ".join(argv)[:60]), "ok": not why, "why": "; ".join(why),
		"exit": outcome.describe(), "tail": "\n".join(tail.strip().splitlines()[-5:])}


def verify(worktree, topic, mainDir):
	path = specPath(mainDir, topic)
	if not os.path.isfile(path):
		return None
	spec = qg_common.loadJson(path)
	defaultTimeout = homeconfig.get("budget", "verify_check_timeout_seconds")
	# Only the repo's protect entries, from the committed file: no languages, so no tool needs to resolve.
	protect = (qg_common.committedJson(worktree, qg_common.CONFIG_FILE) or {}).get("protect") or []
	results = []
	with tempfile.TemporaryDirectory(prefix="verify-") as scratch:
		mapping = {"repo": worktree, "data": os.path.join(scratch, "data"), "tmp": os.path.join(scratch, "tmp")}
		os.makedirs(mapping["tmp"])
		filled = fillSpec(spec, mapping)  # every string of the spec, before anything is copied or run
		copyData(os.path.join(mainDir, spec.get("data", "data")), mapping["data"], spec.get("data_paths") or ["."])
		for name, content in filled["files"].items():
			if os.path.isabs(name) or ".." in name.split("/"):
				raise ValueError(f"file name {name!r} must stay inside {{tmp}}")
			target = os.path.join(mapping["tmp"], name)
			os.makedirs(os.path.dirname(target), exist_ok=True)
			with open(target, "w", encoding="utf-8") as f:
				f.write(content)
		env = {**filled["env"], "DATA_ROOT": mapping["data"]}
		env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
		for check in spec["checks"]:
			results.append(runCheck(check, worktree, env, mapping, protect, defaultTimeout))
	return {"passed": all(r["ok"] for r in results), "checks": results}


def main():
	worktree, topic, run = os.path.abspath(sys.argv[1]), sys.argv[2], runIdOf(sys.argv[3])
	mainDir = os.environ.get("WT_MAIN_DIR") or ""
	out = os.path.join(worktree, ".hook-only", "runs", f"verify-{run}.json")
	try:
		if not os.path.isdir(mainDir):
			raise ValueError("no main checkout (WT_MAIN_DIR)")
		result = verify(worktree, topic, mainDir)
		if result is None:
			return
	except qg_common.SandboxError as error:
		result = {"passed": False, "checks": [], "error": f"environment problem, not the code: {error}"}
	except (OSError, ValueError, KeyError, TypeError, AttributeError, homeconfig.ConfigError) as error:
		result = {"passed": False, "checks": [], "error": f"{type(error).__name__}: {error}"}
	os.makedirs(os.path.dirname(out), exist_ok=True)  # the driver's worktrees have no .hook-only/runs yet
	with open(out, "w", encoding="utf-8") as f:
		json.dump({"run": run, "spec": specPath(mainDir, topic), **result}, f, ensure_ascii=False)


if __name__ == "__main__":
	if len(sys.argv) != 4:
		sys.exit("usage: verify.py <worktree> <topic> <run>")
	try:
		runIdOf(sys.argv[3])
	except ValueError as error:
		sys.exit(f"usage: verify.py <worktree> <topic> <run>: {error}")
	main()
