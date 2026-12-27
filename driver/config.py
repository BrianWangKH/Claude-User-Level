"""Reads the driver's values from config/home.json; the machine's local.json pins the uv program.

Every read returns a fresh copy: a caller that changes a value cannot change what the next caller reads.
"""

import copy
import functools
import json
import os
import sys
import tomllib
import pathlib

CONFIG_DIR = pathlib.Path(__file__).resolve().parents[1] / "config"


class ConfigError(Exception):
	"""A driver value is missing or malformed."""


@functools.lru_cache(maxsize=None)
def _readJson(name):
	with open(CONFIG_DIR / name, encoding="utf-8") as handle:
		return json.load(handle)


def loadJson(name):
	return copy.deepcopy(_readJson(name))


def driverValue(key):
	"""A driver value: home.json's own top-level driver section (a copy)."""
	return copy.deepcopy(_readJson("home.json")["driver"][key])


def homeValue(section, key):
	"""A value of home.json's top-level section (a copy), for a flow limit named by section and key. A missing
	section or key is a ConfigError."""
	try:
		return copy.deepcopy(_readJson("home.json")[section][key])
	except (KeyError, TypeError) as error:
		raise ConfigError(f"home.json has no {section}.{key}") from error


def gateSandbox():
	"""The gate_sandbox section as the gates read it (homeconfig.load): with local.json, and the person's home put in."""
	_configOnPath()
	import homeconfig  # noqa: PLC0415 - config/ is on the path only from here
	try:
		return homeconfig.load("gate_sandbox")
	except homeconfig.ConfigError as error:
		raise ConfigError(f"the gate_sandbox settings can't be read: {error}") from error


def exitCodeMap(key):
	"""A driver exit-code map: home.json lists each name's exit code as a list of exactly one integer (the form of the
	other exit codes, and of the C3 rule's unit-free keys). Returned as {name: integer}; any other shape is a ConfigError."""
	out = {}
	for name, codes in driverValue(key).items():
		if not isinstance(codes, list) or len(codes) != 1 or isinstance(codes[0], bool) or not isinstance(codes[0], int):
			raise ConfigError(f"driver {key}.{name} must be a list of one integer exit code")
		out[name] = codes[0]
	return out


def headlessClaudeFlags():
	"""The flags every driver-launched claude -p session gets, from home.json hooks.headless_claude_flags."""
	return copy.deepcopy(_readJson("home.json")["hooks"]["headless_claude_flags"])


def qualityValue(key):
	"""A quality limit: home.json's own quality section (a copy). A repo's override is read by crap_gate.limitsOf."""
	return copy.deepcopy(_readJson("home.json")["quality"][key])


def priceModels():
	"""The per-model prices (home.json prices.models: USD per million tokens by kind). A copy."""
	return copy.deepcopy(_readJson("home.json")["prices"]["models"])


def driverUvArgs():
	return driverValue("driver_uv_args")


def driverUvCommand():
	"""The uv program (local.json pin, else home.json) plus the pinned argument list up to the trailing command."""
	args = driverUvArgs()
	if "python" not in args:
		raise ConfigError("driver_uv_args has no 'python' command after the uv arguments: the pin list is incomplete")
	prefix = args[:args.index("python")]
	program = _readJson("home.json")["toolchains"]["tools"]["uv"]
	local = _readJson("local.json") if (CONFIG_DIR / "local.json").exists() else {}
	program = local.get("toolchains", {}).get("tools", {}).get("uv", program)
	return [os.path.expanduser(program), *withRequirements(prefix)]


def depsDir():
	return CONFIG_DIR.parent / "deps"


def withRequirements(args):
	"""The arguments with {requirements} replaced by this tree's pinned requirements file and {wheels} by the installed
	wheels (config/wheels.py fill)."""
	filled = [arg.replace("{requirements}", str(depsDir() / "requirements.txt")) for arg in args]
	return _wheels().fill(filled, driverValue("driver_wheels"))


def wheelsDir():
	return _wheels().directory(driverValue("driver_wheels"))


def wheelsEnv():
	return _wheels().environment(driverValue("driver_wheels"))


def _wheels():
	_configOnPath()
	import wheels  # noqa: PLC0415 - config/ is on the path only from here
	return wheels


def _configOnPath():
	if str(CONFIG_DIR) not in sys.path:
		sys.path.append(str(CONFIG_DIR))


def driverPins():
	"""The exact versions of the packages src/deps/pyproject.toml lists."""
	with open(depsDir() / "pyproject.toml", "rb") as handle:
		dependencies = tomllib.load(handle)["project"]["dependencies"]
	return dict(spec.split("==") for spec in dependencies)


def runtimeValue(key):
	"""Read a runtime key from local.json when configured. The catalog is one atomic override."""
	local = loadJson("local.json").get("driver", {}) if (CONFIG_DIR / "local.json").is_file() else {}
	if not isinstance(local, dict):
		raise ConfigError("invalid local driver settings")
	return local.get(key, driverValue(key))


def runtimeProfiles():
	from driver.runtime_profiles import resolve
	return resolve(runtimeValue("driver_runtime_profiles"), driverValue("driver_agent_roles"))
