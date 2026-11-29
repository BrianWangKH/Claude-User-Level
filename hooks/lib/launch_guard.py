"""No worker starts while its worktree holds an uncommitted change under hooks.worker_start_guarded_paths (`.claude/`,
`.mcp.json`): a headless worker loads the settings, hooks, agents, commands, skills and MCP servers found there, and
one session can write them into a sibling worktree through Bash.

refusal(worktree) -> str | None: None when the worker may start; else the text for the person (the paths, and the way
out: commit them or remove them). The reading is scripts/clean_worktree.py pathLeftovers: uncommitted, untracked and
ignored entries count, committed ones and sandbox placeholders don't; git failing or warning is a refusal ("can't
tell"), never a pass. Reads only; runs outside the sandbox (worker-control.py).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/, scripts/ and the hooks/ role directories on sys.path)
import clean_worktree  # noqa: E402
import homeconfig  # noqa: E402

SHOWN = 10  # entries named in the text; the rest is counted


def refusal(worktree):
	"""Why no worker may start in worktree (module doc), or None."""
	paths = list(homeconfig.load("hooks")["worker_start_guarded_paths"])
	where = ", ".join(paths)
	try:
		found = clean_worktree.pathLeftovers(worktree, paths)
	except clean_worktree.Undecidable as error:
		return (f"can't tell whether there are uncommitted changes under {where} ({error}); no worker starts until git "
			f"can be read there ({worktree})")
	if not found:
		return None
	listed = "; ".join(found[:SHOWN]) + (f"; and {len(found) - SHOWN} more" if len(found) > SHOWN else "")
	return (f"uncommitted changes under {where}: {listed}. A headless worker would load them as its settings, hooks, "
		f"agents, commands, skills or MCP servers: commit them, or remove them, then start again ({worktree})")
