"""The environment kinds a repository declares for tests a gate can't run (docs/quality.md, "Tests that need an environment").

They are the section driver_environment_quality_key of the quality file, read at the base commit: a topic can't declare or
change the kind its own tests run in. Each kind names its marker, language, profile, test command, time limit and the product
files its tests are about. The profile, what the sandbox holds and may do, is the person's (home.json
driver_environment_profiles): a repository picks one and can't widen it.

A profile can give built programs of the home (programs, names of toolchains.gate_binaries, never a path). A kind's programs say
where the copy of the repository gets them: where the home in it looks for them. The homes are those of the base, so a topic
can't move the place; a repository that holds none is given nothing.

kindsAt() checks the whole section before it returns any kind. A key that is missing or unknown, a value of another shape, an
unknown profile, a language that is off, two kinds with one marker or a covers pattern that matches no file is an
EnvironmentFault for all of it, never a kind left out. No section is no kind: nothing changes for that repository.
"""

import json
import os
import re
from typing import NamedTuple

from driver import config, git, path_rules, project_test_command, verification_modes

KIND_NAME = re.compile(r"[a-z][a-z0-9-]{0,63}")  # it names the record's file
MARKER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
POLICY = re.compile(r"[a-z]+")
PLACEHOLDERS = {"uv", "wheels"}
KEYS = {"marker", "language", "profile", "command", "timeout_seconds", "covers"}
PROFILE_TEXTS = ("read_only", "links", "etc", "start_check")
PROFILE_SIZES = ("work_max_bytes", "tmp_max_bytes", "shm_max_bytes", "file_max_bytes")
PROFILE_KEYS = {"seccomp_policy", "env", "programs", *PROFILE_TEXTS, *PROFILE_SIZES}
PYTHON = ".py"  # marks are read from Python source (environment_cases)


class EnvironmentFault(Exception):
	"""The environment tests can't be judged: the reason. The caller stops for the person, it never passes."""


class Program(NamedTuple):
	"""A built program the profile gives, for one home in the repository."""
	name: str  # of toolchains.gate_binaries
	place: str  # its path in the copy
	manifest: str  # the Cargo.toml it is built from, a path of the repository


class Kind(NamedTuple):
	name: str
	marker: str
	language: str
	profile: str
	command: list  # with {uv} and {wheels}
	timeoutSeconds: int
	covers: list
	extensions: list  # the language's file extensions
	failedExitCodes: list  # the exit codes of a test command whose tests failed (the language profile's)
	settings: dict  # the profile's content
	openCalls: list  # the syscalls every gate denies and this sandbox does not
	sha256: str  # over the section, the profile and the open calls: an approval is bound to it
	programs: list  # the Programs of the profile, none in a repository that is no home


def homeSection(name):
	"""A section of the home's settings with the machine's local.json, whose loosening is announced (homeconfig.SAFETY)."""
	library = project_test_command.hookLibrary()
	try:
		return library.homeconfig.load(name)
	except library.homeconfig.ConfigError as error:
		raise EnvironmentFault(f"the home's settings can't be read: {error}") from error


def profiles():
	return homeSection("driver")["driver_environment_profiles"]


def isTexts(value):
	return isinstance(value, list) and bool(value) and all(isinstance(item, str) and item for item in value)


def isCount(value):
	return isinstance(value, int) and not isinstance(value, bool) and value > 0


def isPlainPath(path):
	"""An absolute path without a step up: nothing a profile names is reached through "..". """
	return path.startswith("/") and ".." not in path.split("/")


def isEnvironment(env):
	return isinstance(env, dict) and all(isinstance(item, str) for pair in env.items() for item in pair)


def isPolicy(name):
	return isinstance(name, str) and bool(POLICY.fullmatch(name))


def gateBinaries():
	"""{name: its entry} of the programs the home builds for its gates."""
	return {entry["name"]: entry for entry in config.homeValue("toolchains", "gate_binaries")}


def arePrograms(names):
	return (isinstance(names, list) and all(isinstance(name, str) for name in names) and len(set(names)) == len(names)
		and set(names) <= set(gateBinaries()))


def binaryKey(name):
	"""The driver's setting that holds the path of a built program, relative to the home root."""
	return f"driver_{name.replace('-', '_')}_binary"


def homesOf(files):
	"""The directories among a tree's files ("" or with a "/" at the end) that are a home root: homepath.py, by which a home's
	code finds its root, lies in each where it lies in this home."""
	homepath = project_test_command.hookLibrary().homepath
	mark = os.path.relpath(os.path.realpath(homepath.__file__), homepath.HOME_ROOT)
	return sorted(path[:-len(mark)] for path in files if ("/" + path).endswith("/" + mark))


def programsOf(names, files):
	"""The Programs of a tree with files. The place is the shipped setting's: a machine's own path is not in the copy."""
	known = gateBinaries()
	return [Program(name, home + config.driverValue(binaryKey(name)), home + known[name]["manifest"])
		for home in homesOf(files) for name in names]


def profileProblem(profile):
	"""Why a profile can't be used, or ""."""
	if not isinstance(profile, dict) or set(profile) != PROFILE_KEYS:
		return f"needs exactly the keys {', '.join(sorted(PROFILE_KEYS))}"
	fits = {**dict.fromkeys(PROFILE_TEXTS, isTexts), **dict.fromkeys(PROFILE_SIZES, isCount), "seccomp_policy": isPolicy, "env": isEnvironment,
		"programs": arePrograms}
	wrong = [key for key, isRight in fits.items() if not isRight(profile[key])]
	if wrong:
		return f"{', '.join(wrong)} has a wrong value"
	paths = [*profile["read_only"], *profile["links"], *("/" + name for name in profile["etc"])]
	return "" if all(isPlainPath(path) for path in paths) else "names a path that is not plain"


def openCallsOf(policy):
	key = f"seccomp_{policy}_not_denied_syscalls"
	names = homeSection("gate_sandbox").get(key)
	if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
		raise EnvironmentFault(f"gate_sandbox.{key} is not a list of names")
	return names


def sectionProblem(section, languages):
	"""Why one kind's section can't be used, or "": its shape, its marker, its command and its language."""
	if not isinstance(section, dict):
		return "is not an object"
	if set(section) != KEYS:
		return f"has missing or unknown keys: {', '.join(sorted(set(section) ^ KEYS))}"
	if not isinstance(section["marker"], str) or not MARKER.fullmatch(section["marker"]):
		return "marker is not a mark's name"
	if not isCount(section["timeout_seconds"]):
		return "timeout_seconds is not a whole number above 0"
	wrong = [key for key in ("command", "covers") if not isTexts(section[key])]
	if wrong:
		return f"{', '.join(wrong)} is not a non-empty list of strings"
	return placeholderProblem(section["command"]) or languageProblem(section["language"], languages)


def placeholderProblem(command):
	named = set().union(*(project_test_command.hookLibrary().placeholderNames(item) for item in command))
	unknown = sorted("{" + name + "}" for name in named - PLACEHOLDERS)
	return f"command names {', '.join(unknown)}; only {{uv}} and {{wheels}} exist there" if unknown else ""


def languageProblem(language, languages):
	home = config.loadJson("home.json")["toolchains"]["languages"]
	if not isinstance(language, str) or not isinstance(home.get(language), dict):
		return f"language {language!r} is unknown"
	if languages.get(language) is False:
		return f"language {language} is off in this repository"
	if PYTHON not in home[language].get("extensions", []):
		return f"language {language}: a mark can be read from Python tests only"
	return ""


def kindFrom(name, section, languages, files):
	problem = "is not a name for a kind" if not KIND_NAME.fullmatch(name) else sectionProblem(section, languages)
	if problem:
		raise EnvironmentFault(f"kind {name}: {problem}")
	known = profiles()
	if not isinstance(section["profile"], str) or section["profile"] not in known:
		raise EnvironmentFault(f"kind {name}: profile {section['profile']!r} is not one of {', '.join(sorted(known))}")
	settings = known[section["profile"]]
	problem = profileProblem(settings)
	if problem:
		raise EnvironmentFault(f"kind {name}: profile {section['profile']}: {problem}")
	unmatched = [pattern for pattern in section["covers"] if not any(path_rules.pathMatches(path, pattern) for path in files)]
	if unmatched:
		raise EnvironmentFault(f"kind {name}: covers matches no file at the base: {', '.join(unmatched)}")
	language = config.loadJson("home.json")["toolchains"]["languages"][section["language"]]
	openCalls = openCallsOf(settings["seccomp_policy"])
	return Kind(name, section["marker"], section["language"], section["profile"], section["command"], section["timeout_seconds"],
		section["covers"], language["extensions"], language.get("failed_exit_codes", []), settings, openCalls,
		verification_modes.digest({"section": section, "profile": settings, "open_calls": openCalls}), programsOf(settings["programs"], files))


def qualityAt(cwd, commit):
	"""The quality file at commit, {} when the commit has none."""
	name = config.driverValue("driver_quality_config_file")
	try:
		if not git.git(cwd, "ls-tree", "--name-only", commit, "--", name).strip():
			return {}
		document = json.loads(git.git(cwd, "show", f"{commit}:{name}"))
	except (git.GitError, ValueError) as error:
		raise EnvironmentFault(f"{name} can't be read at {commit}: {error}") from error
	if not isinstance(document, dict):
		raise EnvironmentFault(f"{name} at {commit} is not an object")
	return document


def filesAt(cwd, commit):
	return git.git(cwd, "ls-tree", "-r", "-z", "--name-only", commit).split("\0")


def sectionAt(cwd, commit):
	return qualityAt(cwd, commit).get(config.driverValue("driver_environment_quality_key"))


def kindsAt(cwd, base):
	"""{name: Kind} of the quality file at the commit base, {} without the section (module doc)."""
	document = qualityAt(cwd, base)
	key = config.driverValue("driver_environment_quality_key")
	if key not in document:
		return {}
	sections, languages = document[key], document.get("languages") or {}
	if not isinstance(sections, dict) or not isinstance(languages, dict):
		raise EnvironmentFault(f"{key} is not an object of kinds")
	files = filesAt(cwd, base)
	kinds = {name: kindFrom(name, section, languages, files) for name, section in sections.items()}
	markers = [kind.marker for kind in kinds.values()]
	twice = sorted({marker for marker in markers if markers.count(marker) > 1})
	if twice:
		raise EnvironmentFault(f"two kinds have the marker {', '.join(twice)}")
	return kinds
