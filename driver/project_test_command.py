"""The project's test command for the developer and qa prompts: each enabled language's test value from the worktree's quality
file (driver_quality_config_file), with {uv} replaced by the driver's uv program and {wheels} by the installed wheels. The line a prompt carries is never empty:
when the command cannot be read, testCommandLine says why, and the role is told to report BLOCKED with that reason.

The file is read as the worktree has it now. The gates read it at the diff base (merge_checks, crap_gate), so a branch that
changes the command shows the changed command in the prompt before it is merged.
"""

import json
import os
import sys

from driver import config

UV_PLACEHOLDER = "uv"  # the tool placeholder: filled with the driver's uv program (qg_common.expand, as the gates do)
WHEELS_PLACEHOLDER = "wheels"  # the installed wheels' directory


class TestCommandError(Exception):
	"""The project's test command cannot be read: the message names the file, the key or the reason."""


def hookLibrary():
	"""The hook library that fills a test command's placeholders for the gates (qg_common: placeholderNames, expand), reused
	as it is. Its own imports (homeconfig) live in config, so both directories go on the path first."""
	for path in (os.path.join(os.path.dirname(str(config.CONFIG_DIR)), "hooks", "lib"), str(config.CONFIG_DIR)):
		if path not in sys.path:
			sys.path.insert(0, path)
	import qg_common  # noqa: PLC0415 - imported here: the hook library is needed only to fill a command
	return qg_common


def _fill(qg, argv, mapping, where):
	"""argv with every placeholder filled by qg.expand. A placeholder with no value in a prompt (for example {workers}, which
	the gate's suite-ledger grant fills while it runs) is a TestCommandError naming it, never a literal brace."""
	missing = sorted(set().union(*(qg.placeholderNames(item) for item in argv)) - set(mapping))
	if missing:
		names = ", ".join("{" + name + "}" for name in missing)
		raise TestCommandError(f"{where} has placeholder(s) {names} that the quality gates fill only when they run, "
			"so the prompt has no value for them")
	return qg.expand(argv, mapping)


def _quality(cwd):
	name = config.driverValue("driver_quality_config_file")
	try:
		with open(os.path.join(cwd, name), encoding="utf-8") as handle:
			data = json.load(handle)
	except FileNotFoundError as error:
		raise TestCommandError(f"{name} is missing in the worktree") from error
	except (OSError, ValueError) as error:
		raise TestCommandError(f"{name} is unreadable: {error}") from error
	if not isinstance(data, dict):
		raise TestCommandError(f"{name} is not a JSON object")
	return data


def _uvProgram():
	try:
		return config.driverUvCommand()[0]
	except config.ConfigError as error:
		raise TestCommandError(f"the uv program is not configured: {error}") from error


def testCommandsOf(cwd):
	"""[(language, argv)] for each enabled language, sorted by name, with {uv} replaced. A language whose value is false is
	off. TestCommandError when the file, a language, or its test value is missing or malformed, or every language is off."""
	keys = config.driverValue("driver_test_command_keys")
	name = config.driverValue("driver_quality_config_file")
	languages = _quality(cwd).get(keys["languages"])
	if not isinstance(languages, dict) or not languages:
		raise TestCommandError(f"{name} defines no language")
	found = []
	for language, body in sorted(languages.items()):
		if body is False:
			continue
		if not isinstance(body, dict):
			raise TestCommandError(f"languages.{language} is not an object")
		test = body.get(keys["test"])
		if not _argvOf(test):
			raise TestCommandError(f"languages.{language}.{keys['test']} is not a non-empty list of strings")
		agent = body.get(keys["agent"]) if keys["agent"] in body else None
		if keys["agent"] in body and not _argvOf(agent):
			raise TestCommandError(f"languages.{language}.{keys['agent']} is not a non-empty list of strings")
		# the command an agent runs itself when the repo gives one; else the gates' test command
		found.append((language, agent if agent is not None else test,
			f"languages.{language}.{keys['agent'] if agent is not None else keys['test']}"))
	if not found:
		raise TestCommandError(f"{name} turns every language off")
	qg = hookLibrary()
	uv = _uvProgram()
	return [(language, _fill(qg, argv, {UV_PLACEHOLDER: uv, WHEELS_PLACEHOLDER: config.wheelsDir()}, where)) for language, argv, where in found]


def _argvOf(value):
	"""value when it is a non-empty list of non-empty strings, else None."""
	ok = isinstance(value, list) and value and all(isinstance(item, str) and item for item in value)
	return value if ok else None


def testCommandLine(cwd):
	"""The prompt text for the project's test command: one line per enabled language, or the unavailable line with the
	reason. Never an empty string."""
	try:
		commands = testCommandsOf(cwd)
	except TestCommandError as error:
		return config.driverValue("driver_test_command_unavailable").format(reason=str(error))
	template = config.driverValue("driver_test_command_line")
	return "\n".join(template.format(language=language, command=" ".join(argv)) for language, argv in commands)
