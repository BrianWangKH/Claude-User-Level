"""PreToolUse(Bash) [every session, every agent]: no Bash command that starts with `cd <path> &&` or `cd <path>;`
(check).

check: global CLAUDE.md "Tools" says so: the working directory is already the checkout, and a compound `cd`
triggers a permission prompt, which stops auto mode and headless workers. A lone `cd <path>` and `cd` later in a command are
left alone. The denial names the alternatives.

Reads: the hook input.
Writes: nothing.
Output: check(data) returns the PreToolUse deny, or None.
Fails: closed — steps of hook-entry.py's `pre` entry: an exception denies the call (hook-entry.py).
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio

CD_PREFIX = re.compile(r"""^\s*cd\s+("[^"]*"|'[^']*'|[^\s;&|]+)\s*(&&|;)""")


def check(data):
	if data.get("hook_event_name") != "PreToolUse" or data.get("tool_name") != "Bash":
		return None
	command = (data.get("tool_input") or {}).get("command") or ""
	match = CD_PREFIX.match(command)
	if not match:
		return None
	return hookio.refuse("PreToolUse", f"bash-guard: don't start a Bash command with `cd {match.group(1)} "
		f"{match.group(2)}` (global CLAUDE.md, Tools): the working directory is already the checkout. Use "
		"absolute paths, `git -C <path>`, a tool's own directory flag (`go -C`, `uv --directory`), or "
		"`env -C <path> <command>` for a tool that needs its working directory.")
