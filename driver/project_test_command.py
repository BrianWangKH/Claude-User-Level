"""The project's test command for the developer and qa prompts: each enabled language's test value from the worktree's quality
file (driver_quality_config_file), with {uv} replaced by the driver's uv program, {wheels} by the installed wheels and another
tool's placeholder by its program. The line a prompt carries is never empty:
when the command cannot be read, testCommandLine says why, and the role is told to report BLOCKED with that reason.

A language the file chooses for the repository's runs (topic_language.py) needs no entry with a command: the home profile's is
used where the file has none. Every other language needs its own.

The file is read as the worktree has it now. The gates read it at the diff base (merge_checks, crap_gate), so a branch that
changes the command shows the changed command in the prompt before it is merged.
"""

import json
import os
import sys

from driver import config, git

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


def _qualityText(cwd, name, base):
	"""The quality file's text: as the worktree has it now (base None), or at the commit base (git show)."""
	if base is None:
		try:
			with open(os.path.join(cwd, name), encoding="utf-8") as handle:
				return handle.read()
		except FileNotFoundError as error:
			raise TestCommandError(f"{name} is missing in the worktree") from error
		except OSError as error:
			raise TestCommandError(f"{name} is unreadable: {error}") from error
	try:
		done = git.run(cwd, "show", f"{base}:{name}", text=True)
	except git.GitError as error:
		raise TestCommandError(f"{name} cannot be read at the base commit {base}: {error}") from error
	if done.returncode != 0:
		raise TestCommandError(f"{name} is missing at the base commit {base}: {done.stderr.strip()}")
	return done.stdout


def _quality(cwd, base=None):
	name = config.driverValue("driver_quality_config_file")
	try:
		data = json.loads(_qualityText(cwd, name, base))
	except ValueError as error:
		raise TestCommandError(f"{name} is unreadable: {error}") from error
	if not isinstance(data, dict):
		raise TestCommandError(f"{name} is not a JSON object")
	return data


def _entries(quality):
	"""The quality file's languages, the chosen one with the home profile under its entry."""
	from driver import topic_language  # imported here: topic_language imports this module

	try:
		return topic_language.entriesIn(quality)
	except topic_language.LanguageError as error:
		raise TestCommandError(str(error)) from error


def toolMapping(argv, where):
	"""{placeholder: value} of the tools argv names besides {uv} (the driver's own) and {wheels}: home.json toolchains.tools,
	resolved as the gates do."""
	qg = hookLibrary()
	mapping = {UV_PLACEHOLDER: _uvProgram(), WHEELS_PLACEHOLDER: config.wheelsDir()}
	try:
		tools = qg.toolPrograms(qg.homeconfig.load("toolchains"))
		named = set().union(*(qg.placeholderNames(item) for item in argv)) & set(tools) - set(mapping)
		return {**mapping, **{name: qg.toolPath(name, tools[name], where) for name in sorted(named)}}
	except qg.homeconfig.ConfigError as error:
		raise TestCommandError(str(error)) from error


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
	languages = _entries(_quality(cwd))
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
	return [(language, _fill(qg, argv, toolMapping(argv, where), where)) for language, argv, where in found]


def gateTestLanguages(cwd, base=None):
	"""{language: its quality-gates entry} of each enabled language whose gate test command (the key the gates run, with
	the ledger's {workers}) is a non-empty list of strings, from the quality file as the worktree has it (base None) or at
	the commit base. TestCommandError when there is none."""
	keys = config.driverValue("driver_test_command_keys")
	name = config.driverValue("driver_quality_config_file")
	languages = _entries(_quality(cwd, base))
	if not isinstance(languages, dict) or not languages:
		raise TestCommandError(f"{name} defines no language")
	found = {language: body for language, body in sorted(languages.items())
		if isinstance(body, dict) and _argvOf(body.get(keys["test"]))}
	if not found:
		raise TestCommandError(f"{name} has no language with a test command")
	return found


def _argvOf(value):
	"""value when it is a non-empty list of non-empty strings, else None."""
	ok = isinstance(value, list) and value and all(isinstance(item, str) and item for item in value)
	return value if ok else None


def testCommandLine(cwd, role=None):
	"""The prompt text for the project's test command: one line per enabled language, or the unavailable line with the
	reason. Never an empty string. A role the driver runs tests for (test_broker.serves) is given the client line
	(driver_test_broker_command_line) instead: its sandbox cannot reach the suite ledger the suite needs."""
	from driver import test_broker  # imported here: test_broker imports this module

	try:
		if role is not None and test_broker.serves(role):
			template = config.driverValue("driver_test_broker_command_line")
			variable = config.driverValue("driver_test_broker_env_var")
			return "\n".join(template.format(language=language, env_var=variable) for language in gateTestLanguages(cwd))
		commands = testCommandsOf(cwd)
	except TestCommandError as error:
		return config.driverValue("driver_test_command_unavailable").format(reason=str(error))
	template = config.driverValue("driver_test_command_line")
	return "\n".join(template.format(language=language, command=" ".join(argv)) for language, argv in commands)
