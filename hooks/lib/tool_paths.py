"""The programs a gate or suite command names as {tool} placeholders ({uv}, {go}): home.json toolchains "tools" (local.json
applied) checked for shape (toolPrograms), and one tool's absolute path (toolPath). Apart from qg_common.py so that
suite_command.py, which qg_common.py calls for the ledger's grants, can resolve the configured uv without importing it
back (an import cycle). qg_common re-exports both names.
Reads: PATH (shutil.which), the configured paths. Fails: ConfigError naming the tool, the key that needs it and the
local.json fix; never a guessed location. A bare name that is not on PATH is the subclass ToolMissing.
"""
import os
import shutil
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402


class ToolMissing(homeconfig.ConfigError):
	"""A bare tool name that is not on PATH: the tool is not installed on this machine. A ConfigError (a caller that does
	not tell the two apart treats it as one); a path that is no executable and a name that is neither a bare name nor a path
	stay plain ConfigErrors, a wrong pin is not "not installed"."""


def toolPrograms(toolchains):
	"""{tool: program as configured} from home.json toolchains "tools" (local.json applied), checked for shape."""
	tools = {}
	for name, program in (toolchains.get("tools") or {}).items():
		if name.startswith("_"):
			continue
		if not isinstance(program, str) or not program or "{" in program or "}" in program:
			raise homeconfig.ConfigError(f"{homeconfig.where('toolchains')}: tools.{name} must be a program "
				"name or path without braces")
		tools[name] = program
	return tools


def notFound(name, program, where):
	"""The error toolPath raises for a program it can't find: ToolMissing for a bare name that is not on PATH, a plain
	ConfigError for a path that is no executable file and for a name that is neither a bare name nor a path."""
	if program.startswith("~") or os.path.isabs(program):
		kind, why = homeconfig.ConfigError, f"{program!r} is not an executable file"
	elif "/" in program or os.sep in program:
		kind, why = homeconfig.ConfigError, f"{program!r} is neither a bare name nor an absolute or ~ path"
	else:
		kind, why = ToolMissing, f"{program!r} is not on PATH"
	return kind(f"tool {{{name}}} needed by {where}: {why}; set it in "
		f"{homeconfig.path(homeconfig.LOCAL)}: {{\"toolchains\": {{\"tools\": {{\"{name}\": \"<absolute path>\"}}}}}}")


def toolPath(name, program, where):
	"""The absolute path of a tool a command needs. A path (absolute or ~) is expanded and must be an
	executable file; a bare name is looked up on this process's PATH (shutil.which). The gates run commands
	in bwrap, where a name may resolve differently, so the command gets the path found here. Never guesses
	an install location: ConfigError naming the tool, the key that needs it and the local.json fix."""
	isPath = program.startswith("~") or os.path.isabs(program)
	if isPath:
		found = os.path.expanduser(program)
		found = found if os.path.isfile(found) and os.access(found, os.X_OK) else None
	elif "/" in program or os.sep in program:
		found = None
	else:
		found = shutil.which(program)
	if found:
		return os.path.abspath(found)
	raise notFound(name, program, where)
