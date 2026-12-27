"""How a guard-paths entry or another path pattern of the configuration matches a repo-relative path: scripts/path_patterns.py,
the one implementation the quality gates, agent-guard and the session tools use. The driver's modules take it from here.
The file is loaded at the first match, not at import: a command that matches no path (finish-worktree) still runs, and
says what is wrong, in a home whose scripts/ is missing. A match without the file raises ImportError, never an answer."""

import functools
import importlib
import os
import sys

from driver import config


@functools.cache
def _rule():
	scripts = os.path.join(os.path.dirname(str(config.CONFIG_DIR)), "scripts")
	if scripts not in sys.path:
		sys.path.append(scripts)
	return importlib.import_module("path_patterns")


def isGlob(pattern):
	return _rule().isGlob(pattern)


def pathMatches(path, pattern):
	return _rule().pathMatches(path, pattern)


def matchesAny(path, patterns):
	return _rule().matchesAny(path, patterns)
