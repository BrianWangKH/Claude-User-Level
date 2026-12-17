"""The shell of the gate hooks (hooks/gates/): what each thin gate hook shares, and nothing that judges.

A gate hook is a step of hook-entry.py's `pre` entry. It runs one gate of the driver (driver/<gate>.py, which runs the gate's
CLI) or the CRAP command, outside the sandbox, and returns that gate's result as the hook's answer. This module holds the
parts they share:
- triggerArgs: a skill-triggered gate is a Bash command that starts with its trigger (scriptPrefix for the hook files, or
  `mutate-request` for the reviewer's mutants). The call is refused and the gate's result is the reason, as new-worktree's
  script is (hooks/worker/new_worktree.py).
- isCommit: a `git commit` command. The commit gate runs its steps (static, coverage, crap) in that order; it refuses the
  commit on block or error, and lets it go on a pass or a skip (the skip's warnings are shown).
- workDir: .hook-only/gates/ (hook state, written only by hooks), where the commit gate's steps leave their files for the
  next step of the same commit (the facts file, the merged coverage report, the coverage state).

Reads: the hook input. Writes: .hook-only/gates/ (workDir) only.
Output: the hookio refusal or warning, or None.
Fails: as the hook entry: an exception of a gate step denies the call (guard policy).
Kind: rule — the answer text and the trigger match; no gate logic here.
"""
import json
import os
import re
import shlex
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio  # noqa: E402
import hookonly  # noqa: E402
import statefile  # noqa: E402

if homepath.HOME_ROOT not in sys.path:  # the driver package (driver/<gate>.py), beside hooks/
	sys.path.insert(0, homepath.HOME_ROOT)

SCHEMA = 1  # the "schema" of the gate files in .hook-only/gates/ (statefile.writeJson needs an int one, RULES.md S7)
PASS = "pass"
SKIPPED = "skipped"
BLOCK = "block"
ERROR = "error"
SCRIPT_PREFIX = "python3 ~/.claude/hooks/gates/"
COMMIT = re.compile(r"\bgit\b[^|;&]*\bcommit\b")
STATE_NAME = "gates"
FACTS_NAME = "facts.json"  # the static step's facts file (lint-gate own --facts)
REPORT_NAME = "coverage.json"  # the coverage step's merged report
STATE_FILE_NAME = "coverage-state.json"  # the coverage step's state: status, missing paths, derivesTargets, commandHint


def scriptPrefix(script):
	"""The trigger of a gate hook file: its command as the person (or a skill) writes it."""
	return SCRIPT_PREFIX + script


def bashCommand(data):
	"""The Bash command of a PreToolUse input, stripped; None for any other event or tool."""
	if data.get("hook_event_name") != "PreToolUse" or data.get("tool_name") != "Bash":
		return None
	return ((data.get("tool_input") or {}).get("command") or "").strip()


def triggerArgs(data, prefix):
	"""The arguments after the trigger prefix (a list), or None when the command does not start with it as whole words."""
	command = bashCommand(data)
	if command is None or not (command == prefix or command.startswith(prefix + " ")):
		return None
	return shlex.split(command[len(prefix):])


def isCommit(data):
	command = bashCommand(data)
	return command is not None and COMMIT.search(command) is not None


def workDir(root):
	"""<root>/.hook-only/gates, created when missing: the files of one commit's gate steps."""
	path = hookonly.stateDir(root, STATE_NAME)
	os.makedirs(path, exist_ok=True)
	return path


def reportText(gate, status, message):
	"""The first line is the fixed `<gate>: STATUS: <status>`; the message (findings, problems, warnings) follows."""
	return "\n".join([f"{gate}: STATUS: {status}", *([message] if message else [])])


def explicitAnswer(gate, status, message):
	"""A skill-triggered gate: the call is refused and the result is the reason, whatever the status."""
	return hookio.refuse("PreToolUse", reportText(gate, status, message))


def commitAnswer(gate, status, message):
	"""The commit gate: a pass or a skip lets the commit go on (a skip shows its warnings); block and error refuse it."""
	if status in (PASS, SKIPPED):
		return hookio.warnUser(message) if message else None
	return hookio.refuse("PreToolUse", reportText(gate, status, message) + f"\ncommit refused by {gate}.")


def readJson(path):
	with open(path, encoding="utf-8") as handle:
		return json.load(handle)


def writeJson(path, data):
	"""The gate files, written through statefile.writeJson (RULES.md S7): atomic, and the object needs an int "schema"."""
	statefile.writeJson(path, data)
