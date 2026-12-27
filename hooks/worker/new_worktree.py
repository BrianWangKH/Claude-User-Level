"""PreToolUse(Bash) [every session]: create a topic's branch and worktree outside the sandbox, then deny the call.

Fires only when the Bash command is exactly
	bash ~/.claude/skills/new-worktree/new-worktree.sh <type>/<scope>/<topic> [<target>]
(the home as `~` or spelled out). The sandbox mounts .git/worktrees read-only, so the script can't finish there.
This step runs the installed new-worktree.sh (fixed path, never taken from the command) with the branch and optional target, once,
in the session's checkout (CLAUDE_PROJECT_DIR, never the input's cwd, RULES.md X3), with git's hooks and
fsmonitor off. The script (driver/create_worktree_node.py) makes every check (main checkout only, the origin fetch in origin
mode or local mode, branch and path free) before it creates anything. The step then denies the Bash call, so the command never runs in the sandbox;
the deny reason carries the script's exit code and full output and tells the session not to run it again.

A PreToolUse hook runs before the permission check ("PreToolUse hooks run before the permission prompt",
permissions docs, "Extend permissions with hooks"), so the deny holds whatever the permission rules say.

Any other Bash command that names the script (`new-worktree.sh` anywhere in it) is denied without running
anything, with the exact form in the reason: a near miss (a quoted branch, a double space, `$HOME/...`,
`bash -x`, `sh`, another path, an extra argument or a chained command) would otherwise reach the permission
prompt and, if approved, run in the sandbox and leave the empty branch described under "Fails". Exception: a
command that only names the file is let through. It is one when every shell segment (split at `;`, `&&`, `||`,
`|`, `&`, newlines and parentheses) starts with a command of NAMING_COMMANDS (none of which runs a file it is
given) and it has no command substitution, backtick or process substitution. So `grep -n x new-worktree.sh |
head` or `git show HEAD:.../new-worktree.sh` pass; `cat new-worktree.sh | bash`, `xargs`, `find -exec`, `rg`
(its --pre runs a program) and anything unparsable are denied. The list is part of this deny rule, not a tunable
value: a longer list could reopen the hole, so it lives here, not in config.

Reads: the hook input (tool_name, command); CLAUDE_PROJECT_DIR; the run's time limit, home.json
hooks.worktree_script_timeout_seconds (hookio.setting; as in finish_worktree.py and pr_conflict.py).
Writes: nothing itself (the script creates the branch, the worktree and its cost-history copy).
Output: check(data) returns the PreToolUse deny, or None for any call that doesn't name the script and for a
command that only names it.
Fails: closed — an error of the step itself (a time limit that can't be read included, or a timeout) still denies
the call, with the error. Let through,
the command would run in the sandbox, where `git worktree add -b` creates the branch and then fails on
.git/worktrees: an empty branch that makes the next real run refuse.
Kind: flow — creates a topic's branch and worktree in place of the sandboxed session
"""
import os
import re
import shlex
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio

SCRIPT_AT_HOME = "~/.claude/skills/new-worktree/new-worktree.sh"  # the installed script, the home as `~`
SCRIPT = os.path.expanduser(SCRIPT_AT_HOME)
# The branch pattern is new-worktree.sh's own (<feature|fix|plannedfix|hotfix>/<scope>/<topic>, topic 2-4 kebab-case words).
BRANCH = r"((?:feature|fix|plannedfix|hotfix)/[a-z0-9]+/[a-z0-9]+(?:-[a-z0-9]+){1,3})"
TARGET = r"([A-Za-z0-9._][A-Za-z0-9._/-]*)"
COMMAND = re.compile(
	r"^bash (?:~|%s)/\.claude/skills/new-worktree/new-worktree\.sh %s(?: %s)?$" %
	(re.escape(os.path.expanduser("~")), BRANCH, TARGET)
)
# Outside the sandbox no repo hook or fsmonitor program runs with the script's git commands.
SAFE_GIT = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false"}
TIMEOUT_KEY = "worktree_script_timeout_seconds"  # hooks section: how long the script may run
SCRIPT_NAME = "new-worktree.sh"
EXACT_FORM = f"bash {SCRIPT_AT_HOME} <feature|fix|plannedfix|hotfix>/<scope>/<topic> [<target>]"
# Commands that only read or name a file and never run it (module doc); git only with these subcommands, and only
# `-C <path>` / `--no-pager` before them (`-c` could set a pager or diff program).
NAMING_COMMANDS = {"grep", "egrep", "fgrep", "cat", "head", "tail", "wc", "ls", "stat", "file", "diff"}
NAMING_GIT = {"log", "show", "diff", "status", "blame", "ls-files", "add", "commit"}
SEGMENT_BREAKS = {";", "&&", "||", "|", "|&", "&", "(", ")", ";;"}
SUBSTITUTIONS = ("$(", "`", "<(", ">(")
AGAIN = "Do not run the command again."
COMMIT_HINT = (f"For a commit message that names {SCRIPT_NAME}, use `-m \"<text>\"` or `-F <file>` (a heredoc or "
	f"$(...) is refused).")


def deny(text):
	return hookio.refuse("PreToolUse", f"new-worktree hook {text}")


def gitEnv():
	"""The environment with SAFE_GIT as git's command-line config (GIT_CONFIG_COUNT/KEY_n/VALUE_n)."""
	env = dict(os.environ)
	env["GIT_CONFIG_COUNT"] = str(len(SAFE_GIT))
	for index, (key, value) in enumerate(SAFE_GIT.items()):
		env[f"GIT_CONFIG_KEY_{index}"] = key
		env[f"GIT_CONFIG_VALUE_{index}"] = value
	return env


def commandOf(data):
	"""The Bash command of the call, or None for another tool or input without a command."""
	if data.get("tool_name") != "Bash":
		return None
	toolInput = data.get("tool_input")
	command = toolInput.get("command") if isinstance(toolInput, dict) else None
	return command if isinstance(command, str) else None


def branchOf(data):
	"""The branch of an exact new-worktree command, or None for any other call."""
	command = commandOf(data)
	match = COMMAND.match(command.strip()) if command is not None else None
	return match.group(1) if match else None


def argumentsOf(data):
	"""The branch and optional target of an exact new-worktree command."""
	command = commandOf(data)
	match = COMMAND.match(command.strip()) if command is not None else None
	return (match.group(1), match.group(2)) if match else (None, None)


def segments(command):
	"""The command's shell segments as word lists (split at SEGMENT_BREAKS and newlines); ValueError when the
	quoting doesn't parse."""
	lexer = shlex.shlex(command.replace("\n", " ; "), posix=True, punctuation_chars=True)
	lexer.whitespace_split = True
	parts, current = [], []
	for token in lexer:
		if token in SEGMENT_BREAKS:
			parts.append(current)
			current = []
		else:
			current.append(token)
	return [part for part in parts + [current] if part]


def namesOnly(words):
	"""True when the segment starts with a command that only reads or names files (NAMING_COMMANDS, NAMING_GIT)."""
	if words[0] in NAMING_COMMANDS:
		return True
	if words[0] != "git":
		return False
	rest = words[1:]
	while rest and rest[0] in ("-C", "--no-pager"):
		rest = rest[2:] if rest[0] == "-C" else rest[1:]
	return bool(rest) and rest[0] in NAMING_GIT


def onlyNamesTheScript(command):
	"""True when the command names new-worktree.sh but can't run it (module doc); False when unsure."""
	if any(mark in command for mark in SUBSTITUTIONS):
		return False
	try:
		parts = segments(command)
	except ValueError:
		return False
	return bool(parts) and all(namesOnly(words) for words in parts)


def nearMiss():
	return deny(f"refused this command without running anything: it names {SCRIPT_NAME} but is not the exact form "
		f"the hook runs outside the sandbox (in the sandbox the script fails halfway and leaves an empty branch). "
		f"Use exactly, alone, with single spaces and no quotes, options or other commands:\n{EXACT_FORM}\n"
		f"(the topic is 2-4 lowercase kebab-case words; the home as `~` or spelled out). A command that only reads "
		f"the file may use {', '.join(sorted(NAMING_COMMANDS))} or git {', '.join(sorted(NAMING_GIT))}, without "
		f"`$(...)`, backticks or process substitution.\n{COMMIT_HINT}")


def create(data, branch, target=None):
	root = hookio.Hook(data).root()
	timeout = hookio.setting(TIMEOUT_KEY)
	try:
		# nosemgrep: dangerous-subprocess-use-audit — SCRIPT is fixed; validated branch/target values are argv, never shell text.
		result = subprocess.run(["bash", SCRIPT, branch] + ([target] if target else []), cwd=root, env=gitEnv(), capture_output=True, text=True,
			timeout=timeout)
	except subprocess.TimeoutExpired:
		return deny(f"ran new-worktree.sh outside the sandbox and stopped it after {timeout}s; check "
			f"`git worktree list` and `git branch --list {branch}`. {AGAIN}")
	output = (result.stdout + result.stderr).strip()
	return deny(f"ran this command outside the sandbox (exit {result.returncode}); this is its result:\n{output}\n"
		f"{AGAIN}")


def check(data):
	command = commandOf(data)
	if command is None or SCRIPT_NAME not in command:
		return None
	try:
		branch, target = argumentsOf(data)
		if branch is not None:
			return create(data, branch, target)
		return None if onlyNamesTheScript(command) else nearMiss()
	except Exception as error:
		return deny(f"failed ({hookio.errorText(error)}); the call was stopped, so the command did not run in the "
			f"sandbox either. {AGAIN} Report this.")
