"""PreToolUse(Bash) [every session]: fetch origin and check a topic against its target branch outside the sandbox, then deny
the call.

Fires only when the Bash command is exactly
	bash ~/.claude/scripts/pr-conflict.sh <topic>
(the home as `~` or spelled out). A --local check is not this step: it needs no network and runs in the sandbox. The call
runs the installed entry point with the same topic, once, in the session's checkout (CLAUDE_PROJECT_DIR, never the input's
cwd, RULES.md X3), outside the sandbox, where the origin fetch can reach the remote: the logic (driver/pr_conflict_node.py,
checkConflict) fetches origin first in origin flow mode, and a failed fetch is a refusal that checks nothing. The step then
denies the Bash call, so the command never runs in the sandbox; the deny reason carries the script's exit code and full
output and tells the session not to run it again.

Reads: the hook input (tool_name, command); CLAUDE_PROJECT_DIR; the run's time limit, home.json
hooks.worktree_script_timeout_seconds (hookio.setting; as in finish_worktree.py and new_worktree.py).
Writes: nothing itself (the check adds only unreferenced objects to the repo's object store, through git merge-tree).
Output: check(data) returns the PreToolUse deny, or None for any call that is not the exact command.
Fails: closed - an error of the step itself (a time limit that can't be read included, or a timeout) still denies the
call, with the error, so the command does not run in the sandbox either.
Kind: flow - fetches origin and checks a topic in place of the sandboxed session
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import hookio  # noqa: E402

SCRIPT_AT_HOME = "~/.claude/scripts/pr-conflict.sh"  # the installed entry point, the home as `~`
SCRIPT = os.path.expanduser(SCRIPT_AT_HOME)
COMMAND = re.compile(
	r"^bash (?:~|%s)/\.claude/scripts/pr-conflict\.sh ([A-Za-z0-9][A-Za-z0-9/_-]*)$"
	% re.escape(os.path.expanduser("~"))
)
TIMEOUT_KEY = "worktree_script_timeout_seconds"  # hooks section: how long the script may run
AGAIN = "Do not run the command again."


def deny(text):
	return hookio.refuse("PreToolUse", f"pr-conflict hook {text}")


def topicOf(data):
	"""The topic of the exact check command, or None for any other call."""
	if data.get("tool_name") != "Bash":
		return None
	toolInput = data.get("tool_input")
	command = toolInput.get("command") if isinstance(toolInput, dict) else None
	match = COMMAND.match(command.strip()) if isinstance(command, str) else None
	return match.group(1) if match else None


def run(data, topic):
	root = hookio.Hook(data).root()
	timeout = hookio.setting(TIMEOUT_KEY)
	try:
		result = subprocess.run(["bash", SCRIPT, topic], cwd=root, capture_output=True, text=True, timeout=timeout)
	except subprocess.TimeoutExpired:
		return deny(f"check stopped after {timeout}s outside the sandbox. {AGAIN}")
	output = (result.stdout + result.stderr).strip()
	return deny(f"ran this command outside the sandbox (exit {result.returncode}); this is its result:\n"
		f"{output}\n{AGAIN}")


def check(data):
	topic = topicOf(data)
	if topic is None:
		return None
	return run(data, topic)
