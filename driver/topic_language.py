"""The language of a topic: the one its repository chooses, and that language's settings.

The repository's quality file (driver_quality_config_file) names it with the key driver_topic_language_key; without that
key it is driver_minor_fix_coverage_language. The settings are the home profile (home.json toolchains.languages.<name>, or
chosen_languages.<name>, which counts only where a repository names it) with the file's languages.<name> entry laid over it
key by key, a repo key replacing the home's wholesale: what the coverage gate does (coverage-gate-core profile.rs load,
qg_common.languageConfigs). A language the home does not list works from the repository's keys alone.

The file is read at the topic's base commit, never in the worktree: a branch cannot change its own check. (The coverage gate
reads the commands of that language in the checkout it measures, as before; which language it measures comes from here.)
Fails: a file that is not JSON (what it chooses cannot be known), a choice that is not a plain name, and a chosen language whose
entry is false or no object are a LanguageError, never another language. A file that chooses nothing changes nothing: when its
languages value cannot be used, the language works from the home profile, and the gates that read the file say what is wrong.
"""

import json
import re
from typing import NamedTuple

from driver import config, git, packages, project_test_command

PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")


class LanguageError(ValueError):
	"""The repository's choice or its entry cannot be used: the message names the file and the key."""


class Language(NamedTuple):
	name: str
	profile: dict  # the home profile with the repository's entry over it, without "_" keys
	chosen: bool  # the repository names it


def qualityAt(cwd, base):
	"""The repository's quality file at the commit base, {} when that commit has none or holds no JSON object."""
	name = config.driverValue("driver_quality_config_file")
	if not git.git(cwd, "ls-tree", "--name-only", "--full-tree", base, "--", name).strip():
		return {}
	try:
		quality = json.loads(git.git(cwd, "show", f"{base}:{name}"))
	except ValueError as error:
		raise LanguageError(f"{name} at the base commit is not JSON: {error}") from error
	return quality if isinstance(quality, dict) else {}


def languageIn(quality):
	"""The Language a quality file's content selects."""
	name, key = config.driverValue("driver_quality_config_file"), config.driverValue("driver_topic_language_key")
	chosen = key in quality
	language = quality[key] if chosen else config.driverValue("driver_minor_fix_coverage_language")
	if not isinstance(language, str) or PLAIN_NAME.fullmatch(language) is None:
		raise LanguageError(f"{name}: {key} must be the name of a language (letters, digits, - and _), got {language!r}")
	try:
		entry = entryOf(quality, language, name)
	except LanguageError:
		if chosen:
			raise
		entry = {}
	merged = {**homeProfile(language), **entry}
	return Language(language, {key: value for key, value in merged.items() if not key.startswith("_")}, chosen)


def entriesIn(quality):
	"""The languages of a quality file's content, the one it chooses with the home profile under its entry; as the file has them when it
	chooses none."""
	entries = quality.get("languages")
	if config.driverValue("driver_topic_language_key") not in quality:
		return entries
	chosen = languageIn(quality)
	return {**(entries or {}), chosen.name: chosen.profile}


def entryOf(quality, language, name):
	"""The file's own entry of language, {} when it has none. name: the file's, for the errors."""
	entries = quality.get("languages")
	if entries is not None and not isinstance(entries, dict):
		raise LanguageError(f"{name}: languages must be an object")
	entry = (entries or {}).get(language, {})
	if entry is False:
		raise LanguageError(f"{name}: languages.{language} is false, but it is the language of the run")
	if not isinstance(entry, dict):
		raise LanguageError(f"{name}: languages.{language} must be an object or false")
	return entry


def homeProfile(language):
	"""The home's profile of language: one of chosen_languages counts where a repository names the language, as here."""
	toolchains = config.loadJson("home.json")["toolchains"]
	profile = {**toolchains["languages"], **toolchains["chosen_languages"]}.get(language)
	return profile if isinstance(profile, dict) else {}


def languageAt(cwd, base):
	return languageIn(qualityAt(cwd, base))


def languageOf(cwd, baseRef=None):
	"""The Language of the topic at cwd (or of an export of it), read at its base commit."""
	return languageAt(cwd, git.baseCommit(cwd, baseRef))


def scanningIn(scan, failure, baseRef=None):
	"""scan(cwd, language name, ...) as a scanner(cwd, ...) of the topic's own language, for a gate that runs the project's
	tests in the export cwd: the packages the language needs are put there first (packages.place). failure(message): the
	scanner's error result, when the language cannot be read or its packages are missing."""
	def scanner(cwd, *args):
		try:
			base = git.baseCommit(cwd, baseRef)
			language = languageAt(cwd, base)
			if programsAreHere(language):
				packages.place(cwd, cwd, language, packages.topicChanges(cwd, base))
		except (LanguageError, packages.PackagesMissing, git.GitError, OSError) as error:
			return failure(str(error))
		return scan(cwd, language.name, *args)

	return scanner


def programsAreHere(language):
	"""False when a tool the language's test commands name is a bare program name that is not on PATH: the gate then says so
	itself (skipped), and packages nothing can use are not asked for."""
	qg = project_test_command.hookLibrary()
	tools = qg.toolPrograms(qg.homeconfig.load("toolchains"))
	items = [item for key in ("coverage", "test") for item in language.profile.get(key) or [] if isinstance(item, str)]
	for name in {name for item in items for name in qg.placeholderNames(item)} & set(tools):
		try:
			qg.toolPath(name, tools[name], f"languages.{language.name}")
		except qg.ToolMissing:
			return False
		except qg.homeconfig.ConfigError:
			pass  # a wrong pin: the gate's own error
	return True
