"""The flags every headless `claude -p` session a hook starts gets (home.json hooks.headless_claude_flags): settings
only from the user and project sources, never local, and no MCP server it isn't handed (one session can write a sibling
worktree's .claude/ or .mcp.json, and a worker started there would load it). The one reader: hooks/worker/run-steps.py,
hooks/gates/verifier.py and hooks/tools/rehearse.py (not included in the public version)
call flags(); none holds a copy.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402


def flags():
	"""A new list of the configured flags."""
	return list(homeconfig.load("hooks")["headless_claude_flags"])
