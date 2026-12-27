"""PreToolUse(Bash) [every session]: check and remove a finished worktree outside the sandbox, then deny the call.

Fires only when the Bash command is exactly
	bash ~/.claude/skills/finish-worktree/finish-worktree.sh <topic>
(the home as `~` or spelled out). The call runs the installed finish-worktree.sh with --remove, once, in the session's
checkout (CLAUDE_PROJECT_DIR, never the input's cwd, RULES.md X3), outside the sandbox: the script's logic
(driver/finish_worktree_node.py, finishWorktree) makes every check (main checkout, merged, clean, and in origin flow mode a
fresh fetch of origin) before it removes anything, then records the merge and the finish. The step then denies the Bash
call, so the command never runs in the sandbox, where the removal can't happen (plans/ is a sandbox mount); the deny reason
carries the script's exit code and full output and tells the session not to run it again.

Reads: the hook input (tool_name, command); CLAUDE_PROJECT_DIR; the run's time limit, home.json
hooks.worktree_script_timeout_seconds (hookio.setting; as in new_worktree.py and pr_conflict.py).
Writes: nothing itself (the script removes the worktree and writes the queue records).
Output: check(data) returns the PreToolUse deny, or None for any call that is not the exact command.
Fails: closed - an error of the step itself (a time limit that can't be read included, or a timeout) still denies the
call, with the error, so the command does not run in the sandbox either.
Kind: flow - removes a finished worktree in place of the sandboxed session
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio

SCRIPT_AT_HOME = "~/.claude/skills/finish-worktree/finish-worktree.sh"  # the installed script, the home as `~`
SCRIPT = os.path.expanduser(SCRIPT_AT_HOME)
COMMAND = re.compile(
	r"^bash (?:~|%s)/\.claude/skills/finish-worktree/finish-worktree\.sh ([A-Za-z0-9][A-Za-z0-9/_-]*)$"
	% re.escape(os.path.expanduser("~"))
)
TIMEOUT_KEY = "worktree_script_timeout_seconds"  # hooks section: how long the script may run
AGAIN = "Do not run the command again."


def deny(text):
	return hookio.refuse("PreToolUse", f"finish-worktree hook {text}")


def topicOf(data):
	"""The topic of the exact finish-worktree command, or None for any other call."""
	if data.get("tool_name") != "Bash":
		return None
	toolInput = data.get("tool_input")
	command = toolInput.get("command") if isinstance(toolInput, dict) else None
	match = COMMAND.match(command.strip()) if isinstance(command, str) else None
	return match.group(1) if match else None


def remove(data, topic):
	root = hookio.Hook(data).root()
	timeout = hookio.setting(TIMEOUT_KEY)
	try:
		result = subprocess.run(["bash", SCRIPT, topic, "--remove"], cwd=root, capture_output=True, text=True,
			timeout=timeout)
	except subprocess.TimeoutExpired:
		return deny(f"removal stopped after {timeout}s outside the sandbox; check `git worktree list`. {AGAIN}")
	output = (result.stdout + result.stderr).strip()
	return deny(f"ran this command outside the sandbox with --remove (exit {result.returncode}); this is its result:\n"
		f"{output}\n{AGAIN}")


def check(data):
	topic = topicOf(data)
	if topic is None:
		return None
	return remove(data, topic)
