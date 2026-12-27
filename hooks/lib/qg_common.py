"""Shared pieces of the quality gates: config, diff ranges, coverage.

Config: the repo's .claude/quality-gates.json (template: ~/.claude/templates/quality-gates.json) holds
the per-language commands (checkCommands: the optional checks the driver's local-merge node runs after `test`), source
and exclude paths; its "limits" override the home.json quality (homeconfig.load,
~/.claude/config/). Each language it lists is laid over the home toolchain profile of that name
(config/home.json toolchains; languageConfigs): a repo key replaces the profile's wholesale, and the {tool}
placeholders in command keys become the configured programs. A missing config never turns a gate off:
every home profile whose extensions match a file tracked at the diff base or added or changed in the
working tree since (outside the config's "exclude") is enabled on the profile alone (detectLanguages:
only home commands run, so a branch adding a file can't change what runs), whether or not the repo file exists or
lists it; `"languages": {"<lang>": false}` turns a language off. config["detected"] names the languages
enabled that way, so gate messages can say so and how to turn one off (detectedNote), and
config["from_profile"] the keys each language took from its profile (commandHint). Both are left out
when empty. Only neither the repo file nor a detected language means nothing to gate ((None, None)).
A listed language needs a syntax profile in qg_langs.json (syntaxProfile: the one way a gate reads it); without one
the gate refuses with a ConfigError naming the language, never a KeyError or an empty profile.
The repo file and .claude/guard-paths.json are read from
the diff base commit, never the working tree: the commands in it run here, outside Claude Code's
sandbox, so a branch can't change what runs; its config changes take effect once merged.

Worker counts (pytest commands: only the argv from the pytest token or `-m pytest` on is read, pytestStart; any other
command is one process, never counted): every command a gate starts holds the processes it starts in the machine-wide suite ledger
(suite_ledger.py), through workerGrant, by the final argv (workerPlan). {workers} (coverage, test, suite and
select.pytest take it) is the grant the home's own suite runs use (suite_command.reservedWorkers); a fixed -n N,
-n auto or -n logical is held exactly, waiting (bounded, waitBound) until all of it fits (suite_ledger.reserveAll);
no -n or -n 0 is one process (runCommand holds it, failing open). A grant that can't be made raises GrantFailed (a
NotStarted): fail closed. A run whose argv holds {workers} and a fail-fast option (-x, --exitfirst, --maxfail)
goes without xdist, `-n 0` and one held process: xdist reports a fail-fast stop as exit 2, which the mutation
gate reads as an invalid run. A literal count with a fail-fast option, or in select.pytest, is refused at load.

A command that never starts (its program missing or not executable, the shell's or bwrap's "not found":
gate_sandbox not_started_exit_codes / not_started_patterns) raises NotStarted instead of returning an exit
code, so no caller can read it as a red suite, a caught mutant or an expected red.

A command that ran hands back a RunResult (runCommand, runGranted), whose outcome is Exited(code), TimedOut or
NoResult (a run that can't count as an observation). The exit code is private to the outcome:
every gate reads a run through its verdict(failedCodes), exitedWith(codes), killedBySignal() and describe(), so no gate
compares a code itself and only positive evidence (exit 0, or a code the language lists in failed_exit_codes or
red_expected_exit_codes, home.json toolchains) is favourable; a language without the key counts only exit 0.

Commands run in bwrap (home.json gate_sandbox settings, homeconfig.load; runCommand): read-only /, an empty $HOME with
only the configured tool paths put back, other homes and /mnt hidden, a fresh /tmp on disk (a directory under
gate_sandbox tmp_dir inside the first writable root, removed when the command ends), no network, a
cleared environment, no new user namespace (USERNS_LIMIT), and the seccomp filter the Rust gates use, which
hooks/bin/coverage-gate adds when it starts bwrap (sandboxLine). Only a run whose end bwrap itself reports
has an outcome (BwrapStatus); any other is NotStarted, whatever its exit code and output. Hooks run
with the user's full access (code.claude.com/docs/en/sandboxing), and these commands run code agents
wrote. No usable bwrap, or no built coverage-gate -> SandboxError; the command is never run unsandboxed or unfiltered.
bwrap is the absolute path home.json gate_sandbox bwrap_path names (never a PATH lookup), checked to be an
executable file before every use (fail closed). No environment variable turns the sandbox off, not even while pytest runs: a repo's settings env reaches the
hooks, so such a switch would let a repo run its own tests with the person's full access. Inside every root a command reads or writes, the gate_sandbox
"hide_inside" entries (the hooks' state .hook-only, plans) are hidden and the "protect" entries read-only;
a repo's quality-gates.json may add "protect" entries on top of the home.json gate_sandbox settings'.

Changed lines: working tree (uncommitted and untracked included) against the merge-base of HEAD with
the target branch (homeconfig.integrationBranch): a topic reads its creation-time record, and the main
checkout uses its current branch or, in PR mode, that branch's origin copy. While a merge is in progress (MERGE_HEAD) the
base is the one the merge commit will have (`git merge-base <target> HEAD MERGE_HEAD`), so lines taken
unchanged from an target commit being merged aren't this change; what differs from that base, conflict
resolutions and edits made while merging included, still is, and so are the lines of a merged commit that the
target branch doesn't have. The base is then still a commit of the target branch, and the repo config
files are read from it. A MERGE_HEAD that gives no such base (mergingBase: not a commit, the merge-base fails, or
its result shares no history with HEAD) counts as none: the base is then the one without a merge. The skill
scripts branch_change.py and scripts/removed-table.py differ from this while a merge
is in progress: their base (homeconfig.integrationBase) stays the merge-base of HEAD with the target branch.
Test paths from .claude/guard-paths.json ("tests", "qaConfig") are always excluded, plus the config's "exclude".
No diff base (diffBase): in local mode a ConfigError, which the gates report (crap-gate refuses the commit,
mutation holds the reviewer's hand-back once), never a skipped gate; in PR mode, a repo whose origin has
no origin copy of the current branch in PR mode has nothing to diff against, and loadConfig / committedJson give None.

Coverage is parsed into {path: {line: hits}} holding executable lines only:
- LCOV (coverage.py / pytest-cov): `SF:` and `DA:<line>,<hits>`; lines excluded with
  `# pragma: no cover` never appear in DA (with pytest-cov 7.1.0). A relative `SF:` is
  relative to the command's cwd (coverage.py writes paths under it that way), not the repo root.
- Go coverprofile: `mode: ...` then `<import path>/<file>:<l1>.<c1>,<l2>.<c2> <stmts> <count>`; the
  import path is mapped back through the module line of go.mod. A block ending at column 1 does not
  cover its last line.

Where the coverage command writes its report, two shapes: {report}, a file path the tool takes (pytest-cov's
--cov-report=lcov:{report}, Go's -coverprofile={report}); or {report_dir}, an empty directory the gate made for this
run, for a tool that writes into a directory it is given (Jest's coverageDirectory), with the profile key
`coverage_file` naming the report inside it (a relative path with no `..`; both or neither, checkCoverageReport). The
file is read from outside the sandbox, so reportPath resolves it and accepts only a regular file inside the directory
(the command may leave a symlink). No report is no cover, which crap-gate reports as a finding, never a pass.

Coverage targets from the diff: in the coverage key only, an argv item holding {changed_dirs} is repeated
once per directory of the language's changed files, relative to the command's cwd (changedDirs,
expandCoverage), so `--cov={changed_dirs}` becomes `--cov=pkg/a --cov=pkg/b` and a repo needn't list its
packages. A directory, not the file: coverage.py reads a source value as "directories or importable names
(packages or modules)" (coverage.readthedocs.io/en/latest/source.html), so `--cov=pkg/mod.py` is taken as
a module name, never imported, and no report is written (with pytest-cov 7.1.0, coverage
7.17.0); a source directory also reports its never-executed files at its root (same page: "Only importable
files (ones at the root of the tree, or in directories with a __init__.py file)"), which bare --cov never
does. A changed file is always at the root of its own target, so it is reported, executed or not. With
derived targets (derivesTargets) a changed file still missing from the report (e.g. the coverage config
omits it) is a crap-gate finding, never a silent pass. A command without {changed_dirs} (a repo's own
--cov list) runs as written.
"""
import contextlib
import copy
import dataclasses
import fcntl
import hashlib
import json
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
from braces import LITERAL_HINT, badBraces, describe, placeholders  # noqa: E402  (scripts/: the verify spec's brace rule)
import cgroup_guard  # noqa: E402
import clock  # noqa: E402
import homeconfig  # noqa: E402
import hookonly  # noqa: E402
import report_pipe  # noqa: E402
from path_patterns import globRegex, isGlob, pathMatches  # noqa: E402,F401  (scripts/: shared with the session tools)
from rlimit_within_hard import setWithinHard  # noqa: E402  (scripts/: the one cap-to-the-hard-limit rule)
import sandbox_placeholder  # noqa: E402
import suite_command  # noqa: E402
import suite_ledger  # noqa: E402
import wheels  # noqa: E402  (config/)
from tool_paths import ToolMissing, toolPath, toolPrograms  # noqa: E402,F401  (shared with suite_command)

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(".claude", "quality-gates.json")
GUARD_PATHS_FILE = os.path.join(".claude", "guard-paths.json")
LANGS_FILE = os.path.join(HERE, "qg_langs.json")
# {name} in a command key: a home tool ({uv}) is replaced at load, a runtime one is left for expand();
# {{ and }} are str.format escapes and stay as they are.
PLACEHOLDER = re.compile(r"\{\{|\}\}|\{([^{}]*)\}")
REPORT_DIR = "report_dir"  # the coverage run's other report shape: an empty directory, the report named by coverage_file
RUNTIME_PLACEHOLDERS = ("repo", "root", "report", REPORT_DIR)
# Runtime placeholders only the coverage key takes: one argv item per value (module doc).
CHANGED_DIRS = "changed_dirs"
WORKERS = "workers"  # the test commands' placeholder for the worker count the ledger grants (workerGrant)
WORKERS_TOKEN = "{" + WORKERS + "}"
KEEP_WORKERS = {WORKERS: WORKERS_TOKEN}  # expand() with this leaves {workers} in the argv for workerGrant
PATH_PLACEHOLDERS = ("repo", "root")  # what every command's run fills; {report}, {report_dir} only the coverage run (measureCoverage)
WORKER_PLACEHOLDERS = PATH_PLACEHOLDERS + (WORKERS,)
COVERAGE_PLACEHOLDERS = RUNTIME_PLACEHOLDERS + (WORKERS, CHANGED_DIRS)
SUITE_PLACEHOLDERS = WORKER_PLACEHOLDERS
COMMAND_KEYS = ("coverage", "suite", "test", "checks", "go_bin", "env")
# key -> the runtime placeholders it takes, exactly the names its runs fill (a name no run fills would raise in the
# middle of a gate); "select.<key>" is a command of the select block. env and go_bin: RUNTIME_PLACEHOLDERS.
PLACEHOLDERS_BY_KEY = {"coverage": COVERAGE_PLACEHOLDERS, "suite": SUITE_PLACEHOLDERS, "test": WORKER_PLACEHOLDERS,
	"checks": PATH_PLACEHOLDERS, "select.pytest": WORKER_PLACEHOLDERS, "select.python": PATH_PLACEHOLDERS}
SELECT_FALLBACK_PLACEHOLDERS = ("component",)  # select.fallback: the mutated path's first directory (mutation.fallbackArgv)
SELECT_COMMAND_KEYS = ("pytest", "python")
COUNT_KEYS = ("coverage", "test", "suite")  # the keys whose worker count option is checked at load
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
GO_BLOCK = re.compile(r"^(.+):(\d+)\.(\d+),(\d+)\.(\d+) (\d+) (\d+)$")


def handbackStrings(data):
	"""Every string in a SubagentHandback tool_input, in order: its field names aren't documented, so a
	marker line like `NEEDS-TEST:` (handbackText) or a report's first line is
	looked for in all of them."""
	found = []

	def walk(value):
		if isinstance(value, str):
			found.append(value)
		elif isinstance(value, dict):
			for item in value.values():
				walk(item)
		elif isinstance(value, list):
			for item in value:
				walk(item)

	walk(data.get("tool_input") or {})
	return found


def handbackText(data):
	"""Every string in a SubagentHandback tool_input (handbackStrings), joined."""
	return "\n".join(handbackStrings(data))


def hookTimeout(name):
	"""A gate's own deadline in seconds (home.json quality.hook_timeouts, local.json's valid value applied; a
	repo's limits can't change it). Never above the settings.json timeout of its registration, the outer
	ceiling (registry rules hook_ceilings_seconds; homeconfig refuses a deadline above it)."""
	return float(homeconfig.load("quality")["hook_timeouts"][name])


class DeadlineReached(Exception):
	"""The gate's deadline (startDeadline) ran out: the check didn't finish. Never a pass, never a caught mutant."""


_deadline = None  # (monotonic end, hook_timeouts key) of this process's gate, or None (not a gate run)


def startDeadline(name):
	"""Start this process's gate deadline: hookTimeout(name) seconds from now. runCommand gives each command at
	most what is left and raises DeadlineReached when it runs out."""
	global _deadline
	_deadline = (time.monotonic() + hookTimeout(name), name)


def remaining():
	"""Seconds left before the gate's deadline, or None without one."""
	return None if _deadline is None else _deadline[0] - time.monotonic()


def deadlineError(what):
	key = _deadline[1] if _deadline else "?"
	return DeadlineReached(f"{what}: stopped at the gate's deadline (quality.hook_timeouts.{key} "
		f"{hookTimeout(key) if _deadline else '?'} s) before it finished; not a pass")


def deadlineNotice(root, gate, error):
	"""The person's notice of a gate that hit its deadline: a gate-deadline event (eventlog) and stderr. Never
	raises (the gate's own refusal or message carries the failure)."""
	print(f"{gate}: {error}", file=sys.stderr)
	try:
		import eventlog

		key = _deadline[1] if _deadline else ""
		eventlog.emit(root, "gate-deadline", gate, {"gate": gate, "key": key, "seconds": hookTimeout(key) if key else None})
	except Exception as failure:  # the notice is best effort; the gate's answer already says it didn't finish
		print(f"{gate}: gate-deadline event not written ({failure})", file=sys.stderr)


def git(root, *args, check=True):
	result = subprocess.run(["git", "-C", root, *args], capture_output=True, check=check)
	return result.stdout.decode("utf-8", "surrogateescape")


def loadJson(path):
	with open(path, encoding="utf-8") as f:
		return json.load(f)


def diffBase(root):
	"""The diff base commit; None only in PR mode without one (module doc). Local mode without one: ConfigError."""
	mode = homeconfig.flowMode(root)
	try:
		return defaultBase(root, mode)
	except (RuntimeError, subprocess.CalledProcessError) as error:
		if mode == "local":
			raise homeconfig.ConfigError(f"local mode, but no diff base: {error}") from error
		return None


def committedJson(root, relPath):
	"""A repo config file as committed at the diff base, or None (no file there, or PR mode without a base:
	diffBase). Never the working tree: see the module docstring."""
	base = diffBase(root)
	if base is None:
		return None
	text = baseText(root, base, relPath)
	return None if text is None else json.loads(text)


def loadConfig(root):
	"""(config, limits), or (None, None) when there is nothing to gate: PR mode without a diff base
	(diffBase), or neither quality-gates.json at the base nor a file of a language with a home profile
	(detectLanguages). ConfigError when it can't tell (diffBase, the flow mode, a config that doesn't load)."""
	base = diffBase(root)
	if base is None:
		return None, None
	text = baseText(root, base, CONFIG_FILE)
	config = {} if text is None else json.loads(text)
	listed, off = enabledLanguages(config)
	detected = [lang for lang in detectLanguages(root, base, config.get("exclude") or [])
		if lang not in listed and lang not in off]
	if text is None and not detected:
		return None, None
	limits = {**homeconfig.load("quality"), **repoLimits(config.get("limits"))}
	checkReuseSeconds(limits)
	if "languages" in config or detected:
		profileScratch = setLanguages(config, listed, detected)
		if "scratch_exclude" not in config and profileScratch:
			config["scratch_exclude"] = profileScratch
	excludes = list(config.get("exclude") or [])
	guard = committedJson(root, GUARD_PATHS_FILE)
	testPaths = []
	if guard is not None:
		testPaths = list(guard.get("tests") or []) + list(guard.get("qaConfig") or [])
		excludes += testPaths
	config["exclude"] = excludes
	# What only QA writes (guard-paths "tests" and "qaConfig"): the mutation gate reuses a scan when nothing else changed.
	config["test_paths"] = testPaths
	return config, limits


def setLanguages(config, listed, detected):
	"""Sets config["languages"] (those whose tools were found: splitMissingTools), config["unmeasured"] (only when there is one) and the
	origins (markOrigins) from the repo's listed languages and the detected ones; returns the profiles' scratch_exclude."""
	languages, profileScratch = languageConfigs(listed, tolerateMissing=True, chosen=chosenProfile(config))
	for lang in detected:
		languages[lang], scratch = detectedConfig(lang)
		profileScratch += [p for p in scratch if p not in profileScratch]
	config["languages"], unmeasured = splitMissingTools(languages)
	if unmeasured:
		config["unmeasured"] = unmeasured
	markOrigins(config, listed, [lang for lang in detected if lang in config["languages"]])
	return profileScratch


def checkReuseSeconds(limits):
	"""ConfigError unless the limit failed_result_reuse_seconds (home quality, or a repo's limits) is a number of 0
	or more: crap-gate compares a failed result's age with it, and a value it can't compare must not end as either
	"always reuse" or a crash at the check."""
	seconds = limits["failed_result_reuse_seconds"]
	if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0:
		raise homeconfig.ConfigError(f"limits failed_result_reuse_seconds must be a number of 0 or more, got {seconds!r} "
			f"({homeconfig.where('quality')}, or \"limits\" in {CONFIG_FILE})")


def repoLimits(limits):
	"""The repo's "limits", checked only for keys the config merge renamed: an old name is a
	ConfigError naming the new one, so a repo value never silently stops applying."""
	for key in limits or {}:
		new = homeconfig.renamedKey(("quality", key))
		if new:
			raise homeconfig.ConfigError(f"{CONFIG_FILE}: limits.{key} was renamed to limits.{new.split('.', 1)[1]} "
				f"({homeconfig.where('quality')}); rename it")
	return limits or {}


def repoLanguages(entries):
	"""({lang: entry} the repo enables, {langs} it turns off with false). ConfigError for any other value,
	so a typo never silently means off."""
	listed, off = {}, set()
	for lang, entry in (entries or {}).items():
		if entry is False:
			off.add(lang)
		elif isinstance(entry, dict):
			listed[lang] = entry
		else:
			raise homeconfig.ConfigError(f"{CONFIG_FILE}: languages.{lang} must be an object or false")
	return listed, off


def enabledLanguages(config):
	"""repoLanguages of the repo's config, with the language it chooses (chosenProfile) enabled unless it is turned off."""
	listed, off = repoLanguages(config.get("languages"))
	chosen = chosenProfile(config)
	if chosen and chosen not in off:
		listed.setdefault(chosen, {})
		config.setdefault("languages", {})
	return listed, off


def homeProfiles():
	"""{lang: profile} of the home toolchain profiles, "_" keys left out."""
	profiles = homeconfig.load("toolchains").get("languages") or {}
	return {lang: profile for lang, profile in profiles.items() if not lang.startswith("_")}


def chosenProfile(config):
	"""The language a repo's config names with its key language, when the home has a profile for a repo that names it (toolchains
	chosen_languages); else None. Such a profile counts for no other repo, whatever files it holds or lists."""
	name = config.get("language")
	return name if isinstance(name, str) and name in (homeconfig.load("toolchains").get("chosen_languages") or {}) else None


def detectionFiles(root, base):
	"""The files detection looks at: tracked at base, plus what the working tree added or changed since (a
	branch bringing a repo's first file of a language is checked too; the commands still come from the home
	profile, never the branch)."""
	files = {p for p in git(root, "ls-tree", "-r", "-z", "--name-only", base).split("\0") if p}
	files.update(p for p in git(root, "diff", "--name-only", "-z", "--diff-filter=AMR", base, "--").split("\0") if p)
	files.update(untracked(root))
	return sorted(files)


def detectLanguages(root, base, excludes):
	"""Sorted names of the home profiles whose extensions match a detection file (detectionFiles) outside
	excludes."""
	byExtension = {}
	for lang, profile in homeProfiles().items():
		for extension in profile.get("extensions") or []:
			byExtension.setdefault(extension, lang)
	found = set()
	for path in detectionFiles(root, base):
		lang = byExtension.get(os.path.splitext(path)[1])
		if lang and lang not in found and not isExcluded(path, excludes):
			found.add(lang)
	return sorted(found)


def detectedConfig(lang):
	"""(profile config, scratch_exclude) of a language enabled by detection; a ConfigError (a tool its
	commands need is missing) also says how to turn the language off."""
	try:
		languages, scratch = languageConfigs({lang: {}}, tolerateMissing=True)
	except homeconfig.ConfigError as error:
		raise homeconfig.ConfigError(f"{error} ({detectedNote(lang)})") from error
	return languages[lang], scratch


def markOrigins(config, listed, detected):
	"""Sets config["detected"] and config["from_profile"] (module doc), each only when non-empty."""
	if detected:
		config["detected"] = list(detected)
	origins = {}
	for lang, merged in config["languages"].items():
		keys = sorted(set(merged) - set(listed.get(lang) or {}))
		if keys:
			origins[lang] = keys
	if origins:
		config["from_profile"] = origins


def detectedNote(lang):
	"""How a gate message says a language was enabled automatically and how to turn it off."""
	return (f"{lang} was enabled automatically: files with its extensions are tracked and the home profile "
		f"{homeconfig.where('toolchains')} has it; turn it off with \"languages\": {{\"{lang}\": false}} in {CONFIG_FILE}")


def commandHint(config, lang, key):
	"""For a gate message about a command that couldn't run: the key, where its value comes from (the home
	profile or the repo file) and where to override it; for a detected language also how to turn it off."""
	top = key.split(".")[0]
	fromProfile = top in ((config.get("from_profile") or {}).get(lang) or [])
	source = f"the home profile {homeconfig.where('toolchains')}" if fromProfile else CONFIG_FILE
	hint = f"the command is languages.{lang}.{key} (value from {source}); override it in {CONFIG_FILE}"
	if lang in (config.get("detected") or []):
		hint += "; " + detectedNote(lang)
	return hint


def resolveTools(value, tools, where, resolved=None, runtime=RUNTIME_PLACEHOLDERS):
	"""value with every {tool} replaced by the tool's absolute path (toolPath, once per tool and call through
	`resolved`); the runtime placeholders the key takes (`runtime`) and {{ }} kept. ConfigError naming any
	other placeholder, so a typo like {vu} fails at load instead of running a wrong command. Only tools a
	command uses are resolved."""
	resolved = {} if resolved is None else resolved
	if isinstance(value, list):
		return [resolveTools(v, tools, f"{where}[{i}]", resolved, runtime) for i, v in enumerate(value)]
	if isinstance(value, dict):
		return {k: resolveTools(v, tools, f"{where}.{k}", resolved, runtime) for k, v in value.items()}
	if not isinstance(value, str):
		return value

	def substitute(match):
		name = match.group(1)
		if name is None or name in runtime:
			return match.group(0)
		if name == "wheels":  # not a program: the installed wheels' directory (config/wheels.py)
			return wheels.directory(homeconfig.load("driver")["driver_wheels"])
		if name in tools:
			if name not in resolved:
				resolved[name] = toolPath(name, tools[name], where)
			return resolved[name]
		raise homeconfig.ConfigError(f"unknown placeholder {{{name}}} in {where} (tools in "
			f"{homeconfig.where('toolchains')}: {', '.join(sorted(tools))}; runtime: "
			f"{', '.join(runtime)})")

	return PLACEHOLDER.sub(substitute, value)


def profilesFor(toolchains, chosen):
	profiles = toolchains.get("languages") or {}
	return {**profiles, chosen: toolchains["chosen_languages"][chosen]} if chosen else profiles


def languageConfigs(repoLanguages, tolerateMissing=False, chosen=None):
	"""(languages, scratch_exclude): the repo's languages.<lang> entries laid over the home toolchain
	profiles, and the profiles' scratch_exclude for the listed languages (used when the repo has none).
	chosen: the one language whose profile is that of chosen_languages (chosenProfile).

	Every reader of the languages config gets it through loadConfig, which calls this. Per language: the
	profile's keys ("_" comments and scratch_exclude aside), then the repo's, each replacing the profile's
	key wholesale (a list replaces, [] turns it off). A language without a profile is the repo's entry
	alone; loadConfig adds the detected languages (detectedConfig: an empty entry). Tool placeholders in the command keys become
	absolute paths (resolveTools, toolPath: a missing tool fails the load, naming it); {changed_dirs} is
	accepted in coverage only, {workers} in coverage, test, suite and select.pytest (PLACEHOLDERS_BY_KEY), whose
	worker count options are checked too (checkWorkerCounts); other keys are left alone (patterns may hold braces).
	With tolerateMissing (loadConfig), a language whose tool is a bare name not on PATH (ToolMissing) doesn't fail the load: its
	entry is {"unmeasured": <the error text>, "extensions": ...} (splitMissingTools); any other error still raises."""
	toolchains = homeconfig.load("toolchains")
	tools, profiles = toolPrograms(toolchains), profilesFor(toolchains, chosen)
	languages, scratch, resolved = {}, [], {}
	for lang, entry in (repoLanguages or {}).items():
		profile = {k: v for k, v in (profiles.get(lang) or {}).items() if not k.startswith("_")}
		scratch += [p for p in profile.pop("scratch_exclude", None) or [] if p not in scratch]
		merged = {**profile, **copy.deepcopy(entry)}
		try:
			languages[lang] = resolvedLanguage(lang, merged, set(entry), tools, resolved)
		except ToolMissing as error:
			if not tolerateMissing:
				raise
			languages[lang] = {"unmeasured": str(error), "extensions": merged.get("extensions") or []}
	return languages, scratch


def resolvedLanguage(lang, merged, repoKeys, tools, resolved):
	"""merged (a language's profile and repo entry) with its tool placeholders resolved and its commands checked."""
	checkBraces(lang, merged, repoKeys)
	for key in COMMAND_KEYS:
		if key in merged:
			merged[key] = resolveTools(merged[key], tools, f"languages.{lang}.{key}", resolved,
				PLACEHOLDERS_BY_KEY.get(key, RUNTIME_PLACEHOLDERS))
	select = merged.get("select")
	if isinstance(select, dict):
		for key in SELECT_COMMAND_KEYS:
			if key in select:
				select[key] = resolveTools(select[key], tools, f"languages.{lang}.select.{key}", resolved,
					PLACEHOLDERS_BY_KEY.get(f"select.{key}", RUNTIME_PLACEHOLDERS))
	checkWorkerCounts(lang, merged)
	checkCoverageReport(lang, merged)
	checkFailurePatterns(lang, merged)
	return merged


def noCommandsReason(lang, entry):
	"""Why a language entry (profile and repo merged) has no usable commands: it lacks coverage or test; None when it has both."""
	missing = [key for key in ("coverage", "test") if not entry.get(key)]
	if not missing:
		return None
	return (f"no {' or '.join(missing)} command for {lang}: neither the home toolchain profile "
		f"{homeconfig.where('toolchains')} nor languages.{lang} in {CONFIG_FILE} gives one")


def unmeasuredEntry(reason, entry):
	return {"reason": reason, "extensions": entry.get("extensions") or []}


def splitMissingTools(languages):
	"""(languages without the entries languageConfigs marked for a tool that is a bare name not on PATH, {lang: unmeasuredEntry}):
	what loadConfig does, so the load of the other languages goes on."""
	rest, unmeasured = {}, {}
	for lang, entry in languages.items():
		if entry.get("unmeasured"):
			unmeasured[lang] = unmeasuredEntry(entry["unmeasured"], entry)
		else:
			rest[lang] = entry
	return rest, unmeasured


def withoutUnmeasured(config):
	"""config with the languages that have no coverage or test command moved from config["languages"] to config["unmeasured"]
	(noCommandsReason), so crap-gate and mutation, which call this after loadConfig, never see an entry they can't run: no
	KeyError at its commands. Returns config (None as it is)."""
	if config is None:
		return None
	for lang, entry in list((config.get("languages") or {}).items()):
		if (reason := noCommandsReason(lang, entry)):
			del config["languages"][lang]
			config.setdefault("unmeasured", {})[lang] = unmeasuredEntry(reason, entry)
	return config


def unmeasuredChanges(root, base, config):
	"""{language: reason} of the unmeasured languages (config["unmeasured"]) a change since base touches: what a gate that
	skips them tells the person."""
	if not config.get("unmeasured"):
		return {}
	table = {"languages": config["unmeasured"]}
	changed = {languageOf(path, table) for path in changedLines(root, base) if not isExcluded(path, config.get("exclude") or [])}
	return {lang: config["unmeasured"][lang]["reason"] for lang in sorted(changed - {None})}


def zeroCoverageCcn(crapMax):
	"""The CCN limit that stands in for CRAP in a language with no coverage: CRAP at zero coverage is ccn^2 + ccn, so this is
	the largest n with n*n + n <= crapMax (30 gives 5). ConfigError unless crapMax is an integer of 2 or more (below 2 no
	function would be allowed)."""
	if isinstance(crapMax, bool) or not isinstance(crapMax, int) or crapMax < 2:
		raise homeconfig.ConfigError(f"limit crap_max must be an integer of 2 or more, got {crapMax!r} "
			f"({homeconfig.where('quality')}, or \"limits\" in {CONFIG_FILE})")
	return (math.isqrt(1 + 4 * crapMax) - 1) // 2


def mergedEntry(config, lang):
	"""(the repo's entry for lang laid over the home profile's keys, the repo's entry alone); raises for a config that is no
	mapping (unmeasuredReason catches)."""
	config = config or {}
	entry = (config.get("languages") or {}).get(lang)
	entry = entry if isinstance(entry, dict) else {}
	profiles = homeconfig.load("toolchains")["chosen_languages"] if chosenProfile(config) == lang else homeProfiles()
	return {**{k: v for k, v in (profiles.get(lang) or {}).items() if not k.startswith("_")}, **entry}, entry


def unmeasuredReason(config, lang):
	"""None when lang has a usable coverage and test command, else why not (the text a gate shows). Measurable = after the
	home toolchain profile and the repo's entry (config: the repo's gate config) are merged, both `coverage` and `test` are
	there and every tool they name resolves (languageConfigs). Never raises: any ConfigError is itself the reason (a wrong pin
	is unmeasured here, though languageConfigs still raises it for the gates that need the tool), and so is anything else the
	config can do to it, so the lint-gate own check gets no new way to refuse (it takes the stricter limit)."""
	try:
		merged, entry = mergedEntry(config, lang)
		if (reason := noCommandsReason(lang, merged)):
			return reason
		languageConfigs({lang: entry}, chosen=lang if chosenProfile(config or {}) == lang else None)
	except homeconfig.ConfigError as error:
		return str(error)
	except Exception as error:  # a config the probe can't read is unmeasured, never a failure of the gate asking
		return f"the configuration of {lang} can't be read ({type(error).__name__}: {str(error)[:200]})"
	return None


def isRelativeInside(name):
	"""Whether name is a non-empty relative path string with no `..` segment (either slash)."""
	return isinstance(name, str) and bool(name) and not os.path.isabs(name) and ".." not in name.replace("\\", "/").split("/")


def checkCoverageReport(lang, langConfig):
	"""ConfigError unless the report shape of the language's coverage command is whole: `coverage_file` (the report's
	path inside the {report_dir} directory) is a non-empty relative path with no `..` segment, and it goes together
	with {report_dir} in the coverage argv, neither without the other (a directory nobody names a file in, or a file
	name nobody is told to write). A language using {report} alone has neither."""
	usesDir = any(REPORT_DIR in placeholderNames(item) for item in langConfig.get("coverage") or [] if isinstance(item, str))
	where = f"languages.{lang}"
	if "coverage_file" in langConfig:
		name = langConfig["coverage_file"]
		if not isRelativeInside(name):
			raise homeconfig.ConfigError(f"{where}.coverage_file must be a non-empty relative path with no '..' segment "
				f"(the report's place inside {{{REPORT_DIR}}}), got {name!r}")
		if not usesDir:
			raise homeconfig.ConfigError(f"{where}.coverage_file is set but {where}.coverage has no {{{REPORT_DIR}}} to write "
				f"it in: add {{{REPORT_DIR}}} to the command, or drop coverage_file and write the report to {{report}}")
	elif usesDir:
		raise homeconfig.ConfigError(f"{where}.coverage uses {{{REPORT_DIR}}} but {where}.coverage_file is missing: name the "
			f"report file inside that directory")


FAILURE_PATTERN_KEYS = ("failed_test_pattern", "failed_count_pattern")


def checkFailurePatterns(lang, langConfig):
	"""ConfigError naming the key unless each failure pattern the language has (crap-gate's failureListing reads a
	red run's output with them) is a regular expression with exactly one group, the name or the number it finds: a
	pattern that can't be used fails the load, not the gate in the middle of a refusal."""
	for key in FAILURE_PATTERN_KEYS:
		if key not in langConfig:
			continue
		pattern = langConfig[key]
		try:
			groups = re.compile(pattern).groups
		except (re.error, TypeError) as error:
			raise homeconfig.ConfigError(f"languages.{lang}.{key}: {pattern!r} is not a regular expression ({error})") \
				from error
		if groups != 1:
			raise homeconfig.ConfigError(f"languages.{lang}.{key}: {pattern!r} must have exactly one group, has {groups}")


def configStrings(value, where):
	"""(where, string) for every string in value (lists and objects of them), named as resolveTools names them."""
	if isinstance(value, list):
		for i, item in enumerate(value):
			yield from configStrings(item, f"{where}[{i}]")
	elif isinstance(value, dict):
		for key, item in value.items():
			yield from configStrings(item, f"{where}.{key}")
	elif isinstance(value, str):
		yield where, value


def checkBraces(lang, merged, repoKeys):
	"""ConfigError listing every string of the language that str.format couldn't fill when its command runs (expand,
	expandCoverage, commandEnv, mutation.fallbackArgv): in the command keys and the select commands a brace without its
	pair (their {name}s are resolveTools'), in select.fallback any brace but {component} and {{ }}. At load, naming each
	key and where its value comes from (repoKeys: the keys the repo file gave, the rest are the home profile's), so a
	mistyped brace is a config mistake the gates report, never a crash in the middle of one (scripts/braces.py: the
	rule a verify spec follows too). go_bin is left out: no run fills it."""
	select = merged["select"] if isinstance(merged.get("select"), dict) else {}
	parts = [(key, merged[key], None) for key in COMMAND_KEYS if key in merged and key != "go_bin"]
	parts += [(f"select.{key}", select[key], None) for key in SELECT_COMMAND_KEYS if key in select]
	fallback = select.get("fallback")
	if fallback is not None and not isinstance(fallback, str):
		raise homeconfig.ConfigError(f"languages.{lang}.select.fallback must be a string (a directory, e.g. "
			f"\"{{component}}/tests\"), got {fallback!r}")
	if fallback:
		parts.append(("select.fallback", fallback, SELECT_FALLBACK_PLACEHOLDERS))
	problems = []
	for key, value, names in parts:
		source = CONFIG_FILE if key.split(".")[0] in repoKeys else f"the home profile {homeconfig.where('toolchains')}"
		only = f", only {placeholders(names)} is filled" if names else ""
		for where, text in configStrings(value, f"languages.{lang}.{key}"):
			bad = badBraces(text, names)
			if bad:
				problems.append(describe(f"{where} (value from {source})", bad) + only)
	if problems:
		raise homeconfig.ConfigError("braces that are no placeholder: " + "; ".join(problems)
			+ f". A placeholder is a whole {{name}}; {LITERAL_HINT}")


def loadLangs():
	return loadJson(LANGS_FILE)


def syntaxProfile(langs, lang):
	"""The syntax profile of lang in langs (loadLangs), the one way every gate reads it. ConfigError naming the language
	and the two ways out when there is none (or the entry is not a profile, e.g. a `_comment` string): raised where the
	profile is needed, so each event keeps the failure policy it has for any unexpected error."""
	profile = langs.get(lang)
	if not isinstance(profile, dict):
		raise homeconfig.ConfigError(f"no syntax profile for language {lang!r} in {LANGS_FILE}: add one there, or turn the "
			f"language off with \"languages\": {{\"{lang}\": false}} in {CONFIG_FILE}")
	return profile


def isExcluded(path, patterns):
	return any(pathMatches(path, p) for p in patterns)


def languageOf(path, config):
	ext = os.path.splitext(path)[1]
	for name, lang in (config.get("languages") or {}).items():
		if ext in lang.get("extensions", []):
			return name
	return None


def isSource(path, config):
	return bool(languageOf(path, config)) and not isExcluded(path, config["exclude"])


def mergingBase(root, branch):
	"""The base the merge commit in progress will have, or None: no MERGE_HEAD resolving to a commit, no merge base
	of it with HEAD and branch, or one sharing no history with HEAD (forkPoint would fail on it). The checked side
	can write MERGE_HEAD, so one that can't be used never leaves the gates without a base (module doc)."""
	merged = git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD^{commit}", check=False).strip()
	if not merged:
		return None
	try:
		base = git(root, "merge-base", branch, "HEAD", merged).strip()
		forkPoint(root, base)
	except subprocess.CalledProcessError:
		return None
	return base


def defaultBase(root, mode=None):
	"""The merge-base of HEAD with the target branch (homeconfig.integrationBranch in mode, default the
	checkout's); while a merge is in progress, of the target branch with HEAD and MERGE_HEAD, the base the
	merge commit will have once made, where mergingBase has one (module doc). RuntimeError without the branch."""
	mode = mode or homeconfig.flowMode(root)
	branch = homeconfig.integrationBranch(root, mode)
	if branch is None:
		raise RuntimeError("no target branch to diff against (the current branch must have an origin copy in PR mode)")
	return mergingBase(root, branch) or git(root, "merge-base", "HEAD", branch).strip()


def parseDiff(text):
	"""{path: set of added or changed line numbers} from `git diff -U0` output."""
	changed, path = {}, None
	for line in text.splitlines():
		if line.startswith("+++ "):
			target = line[4:]
			path = None if target == "/dev/null" else target[2:] if target.startswith("b/") else target
			if path is not None:
				changed.setdefault(path, set())
		elif path is not None and (match := HUNK.match(line)):
			start, count = int(match.group(1)), int(match.group(2) or "1")
			changed[path].update(range(start, start + count))
	return changed


def untracked(root):
	out = git(root, "ls-files", "--others", "--exclude-standard", "-z")
	return [p for p in out.split("\0") if p and not hookonly.isHookOnlyPath(p)]


def changedLines(root, base):
	"""{path: set of lines} changed in the working tree since base, untracked files included."""
	changed = parseDiff(git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "-M", "--diff-filter=AMR", base, "--"))
	for path in untracked(root):
		try:
			with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
				count = len(f.read().splitlines())
		except OSError:
			continue
		changed[path] = set(range(1, count + 1))
	return {p: lines for p, lines in changed.items() if lines}


def sourceChanges(root, base, config):
	"""{language: {path: lines}} for changed files of a configured language that aren't excluded."""
	out = {}
	for path, lines in changedLines(root, base).items():
		lang = languageOf(path, config)
		if lang and not isExcluded(path, config["exclude"]) and os.path.isfile(os.path.join(root, path)):
			out.setdefault(lang, {})[path] = lines
	return out


def forkPoint(root, base):
	"""Where HEAD's history forked off base: base itself when base is in that history, as defaultBase's is outside a
	merge; while one is in progress it may not be."""
	return git(root, "merge-base", base, "HEAD").strip()


def fingerprint(root, base):
	"""Identifies the code under check: base commit, tracked diff, untracked files, and the fork point when it isn't
	base (crap-gate's checkedChanges also picks the languages to check by it). Sandbox placeholders
	(sandbox_placeholder.isPlaceholder) are left out: they come and go with sandboxed commands, and must not change
	the fingerprint of the same code between a reviewer's first call and its hand-back, which the mutation
	scan, crap-gate's cached result and dispatch-guard's reserve all match on."""
	digest = hashlib.sha256(base.encode())
	fork = forkPoint(root, base)
	if fork != base:
		digest.update(fork.encode())
	digest.update(subprocess.run(["git", "-C", root, "diff", "--binary", base, "--"], capture_output=True, check=True).stdout)
	for path in sorted(p for p in untracked(root) if not sandbox_placeholder.isPlaceholder(os.path.join(root, p))):
		digest.update(path.encode())
		try:
			with open(os.path.join(root, path), "rb") as f:
				digest.update(hashlib.sha256(f.read()).digest())
		except OSError:
			digest.update(b"unreadable")
	return digest.hexdigest()[:20]


def baseText(root, base, path):
	result = subprocess.run(["git", "-C", root, "show", f"{base}:{path}"], capture_output=True)
	return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else None


def readText(root, path):
	with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
		return f.read()


def parseLcov(text, root, cwd=None):
	"""{repo-relative path: {line: hits}}; a relative SF is relative to cwd (default root; module doc)."""
	cover, path = {}, None
	for line in text.splitlines():
		if line.startswith("SF:"):
			sf = line[3:].strip()
			path = os.path.relpath(sf if os.path.isabs(sf) else os.path.join(cwd or root, sf), root)
			cover.setdefault(path, {})
		elif line.startswith("DA:") and path is not None:
			number, hits = line[3:].split(",")[:2]
			cover[path][int(number)] = int(hits)
		elif line == "end_of_record":
			path = None
	return cover


def goModule(moduleDir):
	with open(os.path.join(moduleDir, "go.mod"), encoding="utf-8") as f:
		for line in f:
			if line.startswith("module "):
				return line.split()[1]
	raise RuntimeError(f"no module line in {moduleDir}/go.mod")


def parseGoCover(text, module, moduleRel):
	"""moduleRel: the module directory relative to the repo root ("" for the root)."""
	cover = {}
	for line in text.splitlines():
		match = GO_BLOCK.match(line.strip())
		if not match:
			continue
		name, l1, _, l2, c2, _, count = match.groups()
		if not name.startswith(module + "/"):
			continue
		path = os.path.normpath(os.path.join(moduleRel, name[len(module) + 1:]))
		lines = cover.setdefault(path, {})
		last = int(l2) if int(c2) > 1 else int(l2) - 1
		for number in range(int(l1), max(int(l1), last) + 1):
			lines[number] = max(lines.get(number, 0), int(count))
	return cover


def expand(value, mapping):
	return [expand(v, mapping) for v in value] if isinstance(value, list) else str(value).format(**mapping)


def placeholderNames(item):
	return {match.group(1) for match in PLACEHOLDER.finditer(item) if match.group(1) is not None}


def derivesTargets(langConfig):
	"""Whether the language's coverage command measures the changed files' directories ({changed_dirs})."""
	return any(CHANGED_DIRS in placeholderNames(str(item)) for item in langConfig.get("coverage") or [])


def changedDirs(root, cwd, files):
	"""Sorted directories of files (repo-relative paths under root), relative to cwd; ["."] (all of cwd)
	when files is empty: never an empty target list, which would measure nothing."""
	return sorted({os.path.relpath(os.path.join(root, os.path.dirname(path)), cwd) for path in files or ()}) or ["."]


def expandCoverage(argv, mapping, dirs):
	"""expand() for the coverage command: an item holding {changed_dirs} becomes one item per directory."""
	out = []
	for item in argv:
		if CHANGED_DIRS in placeholderNames(str(item)):
			out += [str(item).format(**mapping, **{CHANGED_DIRS: directory}) for directory in dirs]
		else:
			out.append(expand(item, mapping))
	return out


class SandboxError(RuntimeError):
	"""bwrap is missing or can't create its namespaces; nothing was run."""


class NotStarted(RuntimeError):
	"""A command never ran: its program is missing or can't execute (module doc). Never a test result."""


Cancelled = suite_ledger.Cancelled  # a run or grant given up on its caller's cancel event (runCommand, workerGrant)


class GrantFailed(NotStarted):
	"""The worker count of a command can't be worked out (the ledger, its settings or meminfo can't be used, or the
	count option isn't usable): fail closed, so the command never starts with a guessed count."""


PASSED, FAILED, TIMED_OUT, NO_RESULT = "passed", "failed", "timed_out", "no_result"  # the verdicts of an outcome


class Exited:
	"""A command that ended by itself. Its exit code is private: a gate asks verdict, exitedWith, killedBySignal or
	describe, never compares a code of its own, so the rule for what a code means is in one place."""

	def __init__(self, code):
		self._code = code

	def __repr__(self):
		return f"Exited({self._code})"

	def __eq__(self, other):
		return isinstance(other, Exited) and self._code == other._code

	def __hash__(self):
		return hash(("Exited", self._code))

	def verdict(self, failedCodes):
		"""PASSED on exit 0, FAILED on a code in failedCodes (the language's failed_exit_codes), else NO_RESULT: only
		positive evidence is favourable, and only a listed code is a test failure."""
		if self._code == 0:
			return PASSED
		return FAILED if self._code in failedCodes else NO_RESULT

	def exitedWith(self, codes):
		return self._code in codes

	def killedBySignal(self):
		"""True for the code of a run a signal ended: negative from subprocess (the sandbox process itself), or 128 + the
		signal number, as bwrap and a shell report a child the signal ended."""
		return self._code < 0 or 128 < self._code < 128 + signal.NSIG

	def describe(self):
		return f"exit {self._code}"


class TimedOut:
	"""The command's own timeout ran out and its process group was killed."""

	def __repr__(self):
		return "TimedOut()"

	def __eq__(self, other):
		return isinstance(other, TimedOut)

	def __hash__(self):
		return hash("TimedOut")

	def verdict(self, failedCodes):
		return TIMED_OUT

	def exitedWith(self, codes):
		return False

	def killedBySignal(self):
		return False

	def describe(self):
		return "timed out"


class NoResult:
	"""A run that can't count as an observation, with the reason."""

	def __init__(self, reason):
		self.reason = reason

	def __repr__(self):
		return f"NoResult({self.reason!r})"

	def __eq__(self, other):
		return isinstance(other, NoResult) and self.reason == other.reason

	def __hash__(self):
		return hash(("NoResult", self.reason))

	def verdict(self, failedCodes):
		return NO_RESULT

	def exitedWith(self, codes):
		return False

	def killedBySignal(self):
		return False

	def describe(self):
		return f"no usable result: {self.reason}"


@dataclasses.dataclass(frozen=True)
class RunResult:
	"""What runCommand and runGranted hand back: outcome (Exited,
	TimedOut or NoResult), seconds, the output tail, and the workers the run had and whether its grant waited
	(runGranted; runCommand: 1 and False). Not iterable and without a public exit code, so a caller still unpacking
	the tuple or reading a code fails at once."""
	outcome: object
	seconds: float
	tail: str
	workers: int = 1
	waited: bool = False


def failedCodes(langConfig):
	"""The language's failed_exit_codes; a language without the key has none, so only exit 0 is positive evidence."""
	return langConfig.get("failed_exit_codes") or []


def describeRun(outcome, langConfig, key):
	"""outcome.describe(), and when the language has no `key` (a repo language without a profile) the key that would
	have told a failure from no result, so the message names what to set."""
	text = outcome.describe()
	if key in langConfig or outcome.verdict([]) == TIMED_OUT:
		return text
	return f"{text}; {key} is not set for this language, so only exit 0 counts as a result"


# Short options that take a value (per pytest -h with pytest-cov 7.1.0 and pytest-xdist 3.8.0): in a
# cluster the rest of the token, or the next token, is that value, so a letter after it isn't an option.
VALUE_LETTERS = frozenset("kmrWcpo")
LONG_VALUE_OPTIONS = {"--numprocesses": "count", "--maxprocesses": "max", "--maxfail": None}
AUTO_COUNTS = ("auto", "logical")
AUTO_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"
COUNT_VALUE = re.compile(r"[0-9]+")


def pytestStart(argv):
	"""The index of the first token after the pytest token of an argv (a token whose basename is `pytest`, or the value of
	a `-m` that is `pytest`), or None for a command that does not run pytest (one process, never counted). What comes
	before it, such as uv's own options and its `--` (`uv run -n python -m pytest`, `uv run -- pytest`), is not
	pytest's; only a `--` after the token ends pytest's options (scanOptions)."""
	for at, token in enumerate(argv):
		if os.path.basename(token) == "pytest":
			return at + 1
		if token == "-m" and argv[at + 1:at + 2] == ["pytest"]:
			return at + 2
	return None


def scanOptions(argv):
	"""The options of a pytest command's argv that decide how many processes start, as (name, value, index, offset): name "count"
	(-n V, -nV, -n=V, --numprocesses V, --numprocesses=V, and n inside a single-dash cluster such as -vn2), "max"
	(--maxprocesses, the full name only: pytest takes no abbreviations), or "failfast" (value is the token: -x,
	--exitfirst, --maxfail[=V], a cluster holding x before its first value-taking letter, e.g. -xq, -vx, but not -kx:
	x is the value of -k). value is None when the option has none; index and offset say where the value starts
	(argv[index][offset:]). Nothing after `--` is an option. With pytest + xdist 3.8.0: `--numproc 2`
	is "unrecognized arguments", `-n=2` and `-vn2` start 2 workers, `pytest dir -- -n2` takes -n2 as a path."""
	at = pytestStart(argv)
	while at is not None and at < len(argv):
		token, here = argv[at], at
		at += 1
		if token == "--":
			return
		if token.startswith("--"):
			at = yield from scanLong(argv, token, here, at)
		elif token.startswith("-") and len(token) > 1:
			at = yield from scanCluster(argv, token, here, at)


def scanLong(argv, token, here, at):
	"""scanOptions for one long option; the index of the next token to read."""
	name, hasValue, value = token.partition("=")
	if name == "--exitfirst":
		yield "failfast", token, here, 0
	if name not in LONG_VALUE_OPTIONS:
		return at
	if hasValue:
		found = (value, here, len(name) + 1)
	else:
		found = (argv[at] if at < len(argv) else None, at, 0)
		at += 1
	if name == "--maxfail":
		yield "failfast", token, here, 0
	else:
		yield (LONG_VALUE_OPTIONS[name], *found)
	return at


def scanCluster(argv, token, here, at):
	"""scanOptions for one single-dash token (letters after the dash); the index of the next token to read."""
	failed = False
	for i, letter in enumerate(token[1:], start=1):
		if letter == "x" and not failed:
			failed = True
			yield "failfast", token, here, 0
		elif letter == "n":
			return (yield from scanCount(argv, token, here, i, at))
		elif letter in VALUE_LETTERS:
			return at + (0 if token[i + 1:] else 1)
	return at


def scanCount(argv, token, here, i, at):
	"""scanOptions for the count option n at letter i of a cluster: the rest of the token (after one "="), else the
	next token, is its value."""
	rest = token[i + 1:]
	value = rest[1:] if rest.startswith("=") else rest
	if value:
		yield "count", value, here, len(token) - len(value)
	elif at < len(argv):
		yield "count", argv[at], at, 0
		return at + 1
	else:
		yield "count", None, here, len(token)
	return at


def workerOption(argv):
	"""The worker count a pytest command's argv names (scanOptions): "N", "auto", "logical", "{workers}", or None
	without one or for a command that runs no pytest; with the option repeated the last value wins, as pytest's argparse does. ValueError when the option has no value. The one
	reader the load check and the grant share. Best effort for auto and logical, which pytest-xdist 3.8.0 counts by
	env PYTEST_XDIST_AUTO_NUM_WORKERS, else physical cores (logical: logical CPUs) when psutil is importable, else
	the CPUs this process may use: a repo with psutil may differ (auto over-counts, safe; logical may under-count)."""
	value = None
	for name, found, _, _ in scanOptions(argv):
		if name == "count":
			if found is None:
				raise ValueError("the worker count option has a missing value")
			value = found
	return value


def failFastOption(argv):
	"""The first fail-fast token of an argv (scanOptions), or None. Under xdist a fail-fast stop exits 2, which the
	mutation gate reads as an invalid run: a fail-fast run goes without xdist (workerGrant)."""
	return next((found for name, found, _, _ in scanOptions(argv) if name == "failfast"), None)


def maxProcesses(argv):
	"""The cap --maxprocesses puts on every worker count (the last value), or None: 0 is no cap (xdist tests the value for
	truth). ValueError for a value that isn't an integer of 0 or more (xdist would take min(n, -1))."""
	value = None
	for name, found, _, _ in scanOptions(argv):
		if name == "max":
			value = found
	if value is None or (COUNT_VALUE.fullmatch(value) and int(value) == 0):
		return None
	if not COUNT_VALUE.fullmatch(value):
		raise ValueError(f"--maxprocesses {value!r} is not a whole number of 0 or more")
	return int(value)


def checkWorkerCounts(lang, langConfig):
	"""ConfigError for a command whose worker options can't be counted or can't run: a count that is not {workers},
	auto, logical or a whole number; a fixed count (N of 1 or more, auto, logical) next to a fail-fast option (xdist's
	exit 2, workerGrant); a fixed count in select.pytest (mutation adds -x to those runs: use {workers})."""
	commands = [(f"languages.{lang}.{key}", langConfig.get(key), False) for key in COUNT_KEYS]
	select = langConfig.get("select")
	if isinstance(select, dict):
		commands.append((f"languages.{lang}.select.pytest", select.get("pytest"), True))
	for where, argv, selection in commands:
		if isinstance(argv, list) and all(isinstance(a, str) for a in argv):
			checkWorkerCount(where, argv, selection)


def checkWorkerCount(where, argv, selection):
	try:
		count = workerOption(argv)
		maxProcesses(argv)
	except ValueError as error:
		raise homeconfig.ConfigError(f"{where}: {error}") from error
	if count in (None, WORKERS_TOKEN, "0"):
		return
	if count not in AUTO_COUNTS and not COUNT_VALUE.fullmatch(count):
		raise homeconfig.ConfigError(f"{where}: the worker count {count!r} is not {WORKERS_TOKEN}, auto, logical or a whole number")
	if selection:
		raise homeconfig.ConfigError(f"{where}: the worker count {count} is fixed, but mutation runs the selection with -x, "
			f"which xdist can't do (exit 2); use {WORKERS_TOKEN}")
	token = failFastOption(argv)
	if token:
		raise homeconfig.ConfigError(f"{where}: the worker count {count} with the fail-fast option {token}: xdist ends a "
			f"fail-fast run with exit 2, read as an invalid run; use -n 0 or {WORKERS_TOKEN} (run without xdist)")


def sandboxValue(name, env):
	"""The value the sandboxed command would see for name, in sandboxArgv's order: the command's env, gate_sandbox
	env_set, then env_pass from this process's environment; None when it sees none."""
	if name in (env or {}):
		return str(env[name])
	settings = homeconfig.load("gate_sandbox")
	if name in (settings.get("env_set") or {}):
		return str(settings["env_set"][name])
	if name in (settings.get("env_pass") or []) and name in os.environ:
		return os.environ[name]
	return None


def autoWorkers(argv, env):
	"""The processes xdist starts for -n auto or logical, as far as it can be known here (workerOption doc): 1 with --pdb
	(xdist sets 0, no distribution); else PYTEST_XDIST_AUTO_NUM_WORKERS as the command would see it (not a number:
	ignored as xdist does; 0: 1 process; negative: ValueError); else the CPUs this process may use."""
	if "--pdb" in argv[:argv.index("--") if "--" in argv else len(argv)]:
		return 1
	given = sandboxValue(AUTO_ENV, env)
	try:
		count = int(given)
	except (TypeError, ValueError):
		return len(os.sched_getaffinity(0))
	if count < 0:
		raise ValueError(f"{AUTO_ENV}={given} is not a process count")
	return count or 1


def fixedWorkers(argv, count, env):
	"""The processes a literal count starts (a whole number, auto or logical), --maxprocesses applied; 0 = none."""
	started = autoWorkers(argv, env) if count in AUTO_COUNTS else int(count)
	cap = maxProcesses(argv)
	return min(started, cap) if cap else started


def workerPlan(argv, env):
	"""(how, workers, serial) for a final argv: how "grant" ({workers}: suite_command.reservedWorkers), "all" (hold exactly
	workers, suite_ledger.reserveAll) or "one" (no -n or -n 0: one process, runCommand holds it). serial: a fail-fast
	argv with {workers} runs without xdist (-n 0), holding 1 (workerGrant)."""
	if pytestStart(argv) is None:
		return "one", 1, False
	count, placeholder = workerOption(argv), any(WORKERS_TOKEN in item for item in argv)
	if placeholder and failFastOption(argv):
		return "all", 1, True
	if count == WORKERS_TOKEN or (placeholder and count in (None, "0")):
		return "grant", None, False
	workers = 0 if count in (None, "0") else fixedWorkers(argv, count, env)
	return ("all", workers, False) if workers >= 1 else ("one", 1, False)


def substituteWorkers(argv, workers, serial):
	"""argv with {workers} replaced by workers; serial: as the value of the count option by 0, elsewhere by workers (1)."""
	out = [item.replace(WORKERS_TOKEN, str(workers)) for item in argv]
	if serial:
		for name, value, index, offset in scanOptions(argv):
			if name == "count" and value == WORKERS_TOKEN:
				out[index] = argv[index][:offset] + "0" + argv[index][offset + len(WORKERS_TOKEN):]
	return out


def waitBound(commandTimeout):
	"""The longest a grant may wait: suite_ledger_wait_max_seconds, or less so that what is left of the gate's deadline still
	holds the command's whole timeout (never below 0); the gate's remaining time is unknown without a deadline."""
	longest = suite_ledger.settings()["wait_max_seconds"]
	left = remaining()
	return longest if left is None else min(longest, max(0, left - commandTimeout))


class Granted:
	"""What workerGrant hands the run: argv (final), workers (processes the argv starts), ledgerWorkers (what
	runCommand must hold: 0 when workerGrant holds them), waited (granted without room)."""

	def __init__(self, argv, workers, ledgerWorkers, waited):
		self.argv, self.workers, self.ledgerWorkers, self.waited = argv, workers, ledgerWorkers, waited


_noticed = []


def containment():
	"""The containment of this process (cgroup_guard.detect), the person told once per process, and once per reason across
	processes (cgroup_guard.announceOff), when it is not on although hooks cgroup_guard is "auto"."""
	guard = cgroup_guard.detect()
	if not _noticed:
		_noticed.append(True)
		if guard.reason is not None:
			cgroup_guard.announceOff(guard, cgroup_guard.mainDir())
	return guard


def enterGrant(stack, how, workers, bound, key, cancel=None):
	"""(workers, ledgerWorkers, waited) after entering the grant `how` (workerPlan) into stack; the ledger and meminfo errors
	pass through, and Cancelled once cancel is set during the wait. With a containment on (cgroup_guard), the grant budgets
	its CPUs from the cap; a fixed count holds min(count, cap) CPUs and the memory of the whole count."""
	cap = containment().cap
	capped = {} if cap is None else {"cpus": cap}
	if how == "grant":
		return stack.enter_context(suite_command.reservedWorkers(waitMaxSeconds=bound, **capped,
			**suite_ledger.cancelKwargs(cancel))), 0, False
	if how == "one":
		return 1, 1, False
	cpuWorkers, memory = (workers, {}) if cap is None else (min(workers, cap), {"memoryWorkers": workers})
	granted = stack.enter_context(suite_ledger.reserveAll(cpuWorkers, waitMaxSeconds=bound, **capped, **memory,
		**suite_ledger.cancelKwargs(cancel)))
	if granted.waited:
		sys.stderr.write(f"qg_common.workerGrant: the {key or 'command'} started {workers} worker(s) without room in the "
			"suite ledger (waited the longest it may)\n")
	return workers, 0, granted.waited


@contextlib.contextmanager
def workerGrant(argv, mapping, commandTimeout, waitMaxSeconds=None, env=None, key=None, cancel=None):
	"""The one place a gate command gets its worker count and holds it in the machine-wide suite ledger for the run:
	yields a Granted whose argv is argv expanded with mapping (None: argv is already expanded) and {workers} replaced.
	By the final argv (workerPlan): {workers} -> the grant suite_command.reservedWorkers makes; a fixed -n N, auto or
	logical (best effort, workerOption) -> exactly that many, waited for with suite_ledger.reserveAll; no -n or -n 0 ->
	one process, left to runCommand (ledgerWorkers 1, failing open); an argv with {workers} and a fail-fast option runs
	without xdist (-n 0), holding 1. The wait is waitMaxSeconds, else waitBound(commandTimeout): at most the
	ledger's wait maximum and always leaving the command its whole timeout. A grant that can't be made raises
	GrantFailed (a NotStarted), never a guessed count; KeyError for an unknown placeholder. key names the config key
	in the without-room line on stderr. env: the command's own environment (for PYTEST_XDIST_AUTO_NUM_WORKERS). cancel (a
	threading.Event, or None): the ledger's wait raises Cancelled once it is set (suite_ledger module doc)."""
	final = expand(argv, {**mapping, **KEEP_WORKERS}) if mapping is not None else list(argv)
	with contextlib.ExitStack() as stack:
		try:
			how, count, serial = workerPlan(final, env)
			bound = None if how == "one" else (waitBound(commandTimeout) if waitMaxSeconds is None else waitMaxSeconds)
			workers, ledgerWorkers, waited = enterGrant(stack, how, count, bound, key, cancel)
		except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
			raise GrantFailed(f"the worker count can't be worked out: {error}") from error
		yield Granted(substituteWorkers(final, workers, serial), workers, ledgerWorkers, waited)


def startProblem(program, cwd, env):
	"""Why a command's program can't start, or None: a path must be an executable file, a bare name must be
	on the PATH the command gets (its env's, else this process's, which gate_sandbox env_pass hands on)."""
	if os.sep in program:
		path = program if os.path.isabs(program) else os.path.join(cwd, program)
		return None if os.path.isfile(path) and os.access(path, os.X_OK) else f"{program!r} is not an executable file"
	return None if shutil.which(program, path=(env or {}).get("PATH")) else f"{program!r} is not on PATH"


def startFailed(code, output, settings):
	"""Whether the result of a command that bwrap ran means that its program never started (gate_sandbox not_started_*): a
	launcher between bwrap and the program says so with its exit code. That bwrap itself failed is BwrapStatus's to tell."""
	if code is None or code == 0:
		return False
	return code in settings["not_started_exit_codes"] or any(p in output for p in settings["not_started_patterns"])


SECCOMP_EXEC = "--seccomp-exec"  # the coverage-gate option that starts a bwrap line under the seccomp filter
# No new user namespace inside (sandbox.rs USERNS_LIMIT): bwrap sets the kernel's limit, or fails and starts nothing. Fixed
# here, not a setting, so no configuration turns it off. bwrap accepts the second option only together with the first.
USERNS_LIMIT = ("--unshare-user", "--disable-userns")


class BwrapStatus(report_pipe.ReportPipe):
	"""bwrap's own report on one run (`--json-status-fd`), the one evidence that the command ran. bwrap 0.9.0 writes
	`{ "exit-code": N }` only when its exec of the command succeeded and the command ended: every failure before that
	(namespaces, mounts, the user namespace limit, the filter, the exec) and a bwrap that is killed leave it out. The
	sandbox's side closes the descriptor before anything else, so the command can't write the report. The output's text can't
	show it: a bwrap that the command starts and that is refused prints the same message. Rust twin: bwrap_status.rs."""

	def commandEnded(self):
		"""Whether bwrap, which has ended, reported the end of the command. One JSON object a line, whose other members and
		other objects mean nothing here (man bwrap); what follows a broken line is not trusted."""
		for line in self.lines():
			try:
				report = json.loads(line)
			except ValueError:
				return False
			if isinstance(report, dict) and type(report.get("exit-code")) is int:
				return True
		return False


def coverageGate():
	"""The path of this home's coverage-gate binary (driver.driver_coverage_gate_binary, relative to the home root), the
	one source of the gate sandbox's seccomp filter."""
	return os.path.join(homepath.HOME_ROOT, homeconfig.load("driver")["driver_coverage_gate_binary"])


def coverageGateProblem(path):
	"""Why the binary at path can't start the sandbox, or None."""
	if os.path.isfile(path) and os.access(path, os.X_OK):
		return None
	return (f"{path}, which adds the seccomp filter, is not an executable file "
		"(build it: python3 hooks/tools/build-gates.py coverage-gate)")


def sandboxArgv(argv, cwd, env, writable, readable, settings, home, outer, protect=(), tmpDir=None, launcher=None,
		starter=(), statusFd=None):
	"""The bwrap command line for argv (pure, so it can be tested without bwrap). starter goes in front of it: the program
	and option that start bwrap under the seccomp filter (sandboxLine, checkSandbox). statusFd: the descriptor bwrap writes
	its report to (BwrapStatus), None for the probe, whose own output shows that it ran.

	/tmp is tmpDir bound read-write when given (runCommand: a fresh directory on disk, gate_sandbox tmp_dir), else an
	empty tmpfs (the probe). Mount order matters, later mounts cover earlier ones: read-only /, then /tmp, the
	'hide' paths and $HOME, then the configured tool paths, the paths to read, the writable roots, then
	the protected entries inside each writable root, so those stay read-only, and last the 'hide_inside'
	entries inside every root, readable or writable: an empty read-only tmpfs over a directory, /dev/null
	over a file, so the command sees nothing of them. Missing paths are skipped. The
	environment is cleared: only the env_pass names (from outer, the hook's environment), HOME, the
	env_set values and the command's own env reach the command."""
	def full(path):
		return os.path.abspath(os.path.expanduser(path)) if path.startswith("~") else os.path.abspath(path)

	report = [] if statusFd is None else ["--json-status-fd", str(statusFd)]
	args = [*starter, settings["bwrap_path"], *report, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
		*(["--bind", full(tmpDir), "/tmp"] if tmpDir else ["--tmpfs", "/tmp"])]
	for path in settings.get("hide") or []:
		if os.path.isdir(path):
			args += ["--tmpfs", path]
	args += ["--tmpfs", home]
	for path in settings.get("home_read") or []:
		if os.path.exists(full(path)):
			args += ["--ro-bind", full(path), full(path)]
	for path in settings.get("home_write") or []:
		if os.path.exists(full(path)):
			args += ["--bind", full(path), full(path)]
	for path in readable:
		if path and os.path.exists(path):
			args += ["--ro-bind", full(path), full(path)]
	for path in writable:
		if path and os.path.exists(path):
			args += ["--bind", full(path), full(path)]
	for path in writable:
		for entry in [*(settings.get("protect") or []), *protect]:
			inner = os.path.join(full(path), entry) if path else ""
			if inner and os.path.lexists(inner):
				args += ["--ro-bind", inner, inner]
	for path in [*readable, *writable]:
		for entry in settings.get("hide_inside") or []:
			inner = os.path.join(full(path), entry) if path else ""
			if inner and os.path.isdir(inner):
				args += ["--tmpfs", inner, "--remount-ro", inner]
			elif inner and os.path.lexists(inner):
				args += ["--ro-bind", "/dev/null", inner]
	# A broad read/write root is mounted after 'hide'; restore nested hidden directories afterward. An explicit narrower
	# grant below a broad hidden root still takes effect.
	for hidden in settings.get("hide") or []:
		path = full(hidden)
		if os.path.isdir(hidden) and any(
			path != root and (root == os.sep or path.startswith(root + os.sep))
			for root in map(full, [*readable, *writable])):
			args += ["--tmpfs", path]
	args += [*USERNS_LIMIT, "--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--clearenv"]
	values = {name: outer[name] for name in settings.get("env_pass") or [] if name in outer}
	values.update({"HOME": home, **(settings.get("env_set") or {}), **(env or {})})
	for name, value in values.items():
		args += ["--setenv", name, str(value)]
	if launcher is not None:
		launcherPath = "/tmp/.claude-home-gate-sandbox"
		args += ["--ro-bind", launcher, launcherPath]
		# Use the mounted view's real paths. The launcher resolves system aliases
		# and leaves bwrap's nested read-only and hidden mounts in place.
		systemRead = ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/proc")
		grants = [("--ro", full(path)) for path in systemRead if os.path.exists(full(path))]
		grants += [("--mounted-ro", full(path)) for path in (*readable, *(settings.get("home_read") or []))
			if path and os.path.exists(full(path))]
		grants += [("--rw", full(path)) for path in (*writable, *(settings.get("home_write") or []))
			if path and os.path.exists(full(path))]
		grants += [("--rw", "/tmp"), ("--rw", "/dev")]
		argv = [launcherPath, *(value for grant in grants for value in grant), "--", *argv]
	return args + ["--chdir", full(cwd), "--", *argv]


def pinnedLauncher(stack, settings, home):
	"""Stage the exact pinned image for a read-only bwrap bind, outside the tested checkout."""
	digest = settings.get("landlock_launcher_sha256")
	if not digest:
		return None
	if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
		raise SandboxError("gate_sandbox landlock_launcher_sha256 must be a lowercase SHA-256")
	installed = os.path.join(home, ".local", "libexec", "claude-home", "gate-sandbox")
	try:
		with open(installed, "rb") as source:
			image = source.read()
		if hashlib.sha256(image).hexdigest() != digest:
			raise SandboxError("Gate Landlock launcher SHA-256 does not match the configured pin")
		directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="gate-landlock-image-"))
		path = os.path.join(directory, "gate-sandbox")
		with open(path, "xb") as output:
			output.write(image)
		os.chmod(path, 0o500)
		return path
	except OSError as error:
		raise SandboxError(f"cannot stage Gate Landlock launcher: {error}") from error


_probed = []
PROBE_WORD = "gate-sandbox-probe"  # what the probe's command prints: a program that never ran it prints something else


def bwrapProblem(settings):
	"""Why gate_sandbox bwrap_path can't be the sandbox, or None: it must be an absolute path to an executable file.
	bwrap is never looked up on PATH: a repo's settings env reaches the hooks and could put a fake one first."""
	path = settings.get("bwrap_path")
	if not isinstance(path, str) or not os.path.isabs(path):
		return f"gate_sandbox bwrap_path {path!r} is not an absolute path"
	if not os.path.isfile(path) or not os.access(path, os.X_OK):
		return f"gate_sandbox bwrap_path {path} is not an executable file"
	return None


def checkSandbox(settings, home):
	"""Raises SandboxError unless the coverage-gate binary (coverageGateProblem) starts the configured bwrap (bwrapProblem)
	under the seccomp filter with the same options a real run uses; the start is tried once per process."""
	binary = coverageGate()
	problem = bwrapProblem(settings) or coverageGateProblem(binary)
	if problem:
		raise SandboxError(f"bwrap unavailable: {problem}")
	if _probed:
		return
	probe = sandboxArgv(["echo", PROBE_WORD], "/", {}, [], [], settings, home, {}, starter=(binary, SECCOMP_EXEC))
	try:
		# nosemgrep: dangerous-subprocess-use-audit — starts the configured bwrap probe with a fixed argv vector.
		result = subprocess.run(probe, capture_output=True, stdin=subprocess.DEVNULL,
			timeout=settings["probe_timeout_seconds"])
	except (OSError, subprocess.TimeoutExpired) as error:
		raise SandboxError(f"bwrap unavailable: {error}") from error
	if result.returncode != 0:
		said = (result.stderr.strip() or result.stdout.strip()).decode("utf-8", "replace")[-500:]
		raise SandboxError(f"bwrap unavailable: started by {binary}: {said}")
	if result.stdout.decode("utf-8", "replace").strip() != PROBE_WORD:
		raise SandboxError(f"bwrap unavailable: {binary} did not run the probe in the sandbox")
	_probed.append(True)


def limitsPreexec(limits):
	"""The preexec_fn that sets limits {"nproc": processes, "data_kb": private memory in KB} on the child before it
	runs (setWithinHard). RLIMIT_DATA counts bytes, so KB are scaled; RLIMIT_NPROC isn't."""
	wanted = ((resource.RLIMIT_NPROC, limits["nproc"]), (resource.RLIMIT_DATA, limits["data_kb"] * 1024))

	def apply():
		for which, value in wanted:
			setWithinHard(which, value)

	return apply


def startSandboxed(command, cwd, env, argv, limits, passFds=()):
	"""The Popen of the sandboxed command in its own session, limits (limitsPreexec) set on it; NotStarted when it
	or the limits can't be set (a failed preexec_fn only reaches Python as a SubprocessError). passFds: the
	descriptors the process keeps (the report pipes: the containment's, which the shim never hands on, and bwrap's)."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — executes the sandbox argv produced by sandboxArgv; shell=False is required.
		return subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
			stderr=subprocess.STDOUT, start_new_session=True, pass_fds=passFds,
			preexec_fn=limitsPreexec(limits) if limits else None)
	except (subprocess.SubprocessError, OSError) as error:
		what = (f"suite limits (nproc {limits['nproc']}, data {limits['data_kb']} KB) couldn't be set"
			if isinstance(error, subprocess.SubprocessError) else f"{argv[0]!r} can't start")
		raise NotStarted(f"{what}: {error}") from error


RUN_PREFIX = "run-"  # a command's /tmp directory under gate_sandbox tmp_dir
RUN_LOCK_SUFFIX = ".lock"  # beside it: held (flock) by the hook process while the command runs


def sweepEndedRuns(parent):
	"""Remove the run directories under parent whose run ended without removing its own (the hook process was killed:
	no finally ran), read-only content included: the ones whose lock file can be locked. A lock that is held is a
	live run's; a run directory without a lock file can't be told from a live one and is left alone, as is every
	name without the run prefix. A lock file is opened without following a link, and a run entry that is a link is
	only unlinked (removeTree). A lock file whose directory is gone is removed; one whose directory couldn't be
	removed stays for the next sweep. Housekeeping, so it never stops the run that does it: a parent that can't be
	listed or an entry that can't be removed is said on stderr and the rest goes on. Called under the parent's lock
	(newRunDir)."""
	try:
		names = os.listdir(parent)
	except OSError as error:
		sys.stderr.write(f"qg_common.sweepEndedRuns: {parent} can't be listed, nothing swept ({error})\n")
		return
	for name in names:
		if not (name.startswith(RUN_PREFIX) and name.endswith(RUN_LOCK_SUFFIX)):
			continue
		lockPath = os.path.join(parent, name)
		try:
			fd = os.open(lockPath, os.O_RDWR | os.O_NOFOLLOW)
		except OSError:  # a link, or gone meanwhile: not a lock this sweep may take
			continue
		try:
			fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
			endRun(lockPath[:-len(RUN_LOCK_SUFFIX)])
		except BlockingIOError:  # held: its run is live
			pass
		except OSError as error:
			sys.stderr.write(f"qg_common.sweepEndedRuns: {lockPath[:-len(RUN_LOCK_SUFFIX)]} of a run that ended "
				f"can't be removed, left for the next sweep ({error})\n")
		finally:
			os.close(fd)


def endRun(path):
	"""Remove the run directory path, then its lock file; the lock file stays while the directory does, so a sweep
	tries again. For the run's owner at its end, or a sweep holding the lock of a run that ended."""
	removeTree(path)
	if not os.path.lexists(path):
		with contextlib.suppress(FileNotFoundError):
			os.unlink(path + RUN_LOCK_SUFFIX)


def newRunDir(parent):
	"""(path, lock descriptor) of a fresh run directory under parent, its lock file made and locked. Under a lock on
	parent itself (a flock on the directory: no file of its own stays behind), so a sweep never sees a run directory
	whose lock is not yet held; the runs that ended are swept first (sweepEndedRuns)."""
	parentFd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
	try:
		fcntl.flock(parentFd, fcntl.LOCK_EX)
		sweepEndedRuns(parent)
		path = tempfile.mkdtemp(prefix=RUN_PREFIX, dir=parent)
		try:
			lockFd = os.open(path + RUN_LOCK_SUFFIX, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
		except OSError:
			removeTree(path)
			raise
		fcntl.flock(lockFd, fcntl.LOCK_EX)
		return path, lockFd
	finally:
		os.close(parentFd)


@contextlib.contextmanager
def commandTmp(root, settings):
	"""A fresh directory for one command's /tmp under gate_sandbox tmp_dir inside root (the command's first writable
	root), removed when the block ends: on disk, so its files don't hold memory, and inside root's .hook-only. A hook
	process that is killed runs no cleanup and leaves the directory, with whatever read-only content the command
	made (which `git worktree remove` can't delete): the next command that starts under the same root removes it
	(newRunDir; home.json _note_tmp_dir). NotStarted when the directory can't be made."""
	parent = os.path.join(root, settings["tmp_dir"])
	try:
		os.makedirs(parent, exist_ok=True)
		path, lockFd = newRunDir(parent)
	except OSError as error:
		raise NotStarted(f"its /tmp ({parent}) can't be made: {error}") from error
	try:
		yield path
	finally:
		try:
			endRun(path)
		finally:
			os.close(lockFd)


def removeTree(path):
	"""Remove path whole, read-only directories a command left included (made writable first, top down). A symbolic
	link is never followed: this runs with the person's full access on what a sandboxed command wrote, so a link to
	any other directory must not get that directory's mode changed (chmod follows links); rmtree removes the link
	itself."""
	if os.path.islink(path):
		os.unlink(path)
		return
	try:
		# nosemgrep: insecure-file-permissions — 0700 grants access only to the owner so cleanup can traverse the tree.
		os.chmod(path, 0o700)  # a root the command left unreadable (mode 000) can't be walked otherwise
	except OSError:
		pass
	for dirpath, dirs, _ in os.walk(path):
		for name in dirs:
			inner = os.path.join(dirpath, name)
			if os.path.islink(inner):
				continue
			try:
				# nosemgrep: insecure-file-permissions — 0700 grants access only to the owner during cleanup.
				os.chmod(inner, 0o700)
			except OSError:
				pass
	shutil.rmtree(path, ignore_errors=True)


def communicate(proc, timeout, cancel, pollSeconds, what):
	"""(output, None) of proc as Popen.communicate(timeout=timeout); with a cancel event the wait goes in steps of
	pollSeconds (communicate may be called again after its timeout, nothing is lost), and once the event is set the
	process group is killed and Cancelled raised. subprocess.TimeoutExpired when the timeout runs out, as communicate."""
	if cancel is None:
		return proc.communicate(timeout=timeout)
	end = None if timeout is None else time.monotonic() + timeout
	while True:
		step = pollSeconds if end is None else min(pollSeconds, max(0, end - time.monotonic()))
		try:
			return proc.communicate(timeout=step)
		except subprocess.TimeoutExpired:
			if cancel.is_set():
				os.killpg(proc.pid, signal.SIGKILL)
				proc.communicate()
				raise Cancelled(f"{what}: cancelled while it ran") from None
			if end is not None and time.monotonic() >= end:
				raise


def waitForRun(proc, channel, timeout, capped, cancel, settings, what):
	"""(output, exit code or None on the command's own timeout, the containment's Verdict or None without a channel) of a
	started proc. On a timeout the verdict is read before the process group is killed (its scope is gone after); the
	gate's deadline (capped) raises DeadlineReached instead, as without a containment. Any other way out of the wait (an
	interrupt) kills the process group before it is raised again: the sandboxed command never outlives its gate."""
	try:
		out, _ = communicate(proc, timeout, cancel, None if cancel is None else settings["cancel_poll_seconds"], what)
		return out, proc.returncode, channel and channel.endedVerdict()
	except subprocess.TimeoutExpired:
		verdict = channel and channel.timeoutVerdict()
		os.killpg(proc.pid, signal.SIGKILL)
		out, _ = proc.communicate()
		if capped:  # the gate's deadline, not the command's own timeout: never read as a timed-out mutant
			raise deadlineError(what)
		return out, None, verdict
	except Cancelled:
		raise  # communicate killed the group
	except BaseException:
		with contextlib.suppress(ProcessLookupError):
			os.killpg(proc.pid, signal.SIGKILL)
		proc.communicate()
		raise


class ContainedLine:
	"""What contained hands out: command (the sandbox line, in its scope when the containment is on), env (the environment
	systemd's programs get, None without a scope), passFds (what the process must keep open: the pipes of the scope's and of
	bwrap's report) and channel (the scope's report, None without one). The caller starts command, calls started(), waits, then
	asks verdict() before the block ends."""

	def __init__(self, guard, line, channel):
		self.command, self.env, self.channel = guard.wrap(line.command, channel, line.status.passFds), guard.env(), channel
		self.pipes = [line.status] if channel is None else [channel, line.status]
		self.passFds = tuple(fd for pipe in self.pipes for fd in pipe.passFds)

	def started(self):
		"""The process runs and holds the write ends; this process lets go of its own."""
		for pipe in self.pipes:
			pipe.closeWrite()

	def verdict(self):
		"""The Verdict of the run that ended, for runOutcome; None without a containment."""
		return None if self.channel is None else self.channel.endedVerdict()


@contextlib.contextmanager
def contained(guard, line, ledgerWorkers, who):
	"""The one way a sandbox line gets into the containment `guard` (cgroup_guard): a ContainedLine for the SandboxLine, with
	ledgerWorkers held in the suite ledger while the block runs. runSandboxed starts it for the hooks' gates,
	driver/red_check.py for the red-check. The channel is closed on every exit."""
	channel = guard.channel()
	try:
		with suite_ledger.heldOrWarned(ledgerWorkers, who):
			yield ContainedLine(guard, line, channel)
	finally:
		if channel is not None:
			channel.close()


def runSandboxed(guard, line, cwd, limits, ledgerWorkers, timeout, capped, cancel):
	"""waitForRun's result for the SandboxLine started under the containment `guard` (contained), or started as it is (the
	hook's PATH). A start that fails is NotStarted whatever the guard, never a rerun without it."""
	with contained(guard, line, ledgerWorkers, "qg_common.runCommand") as run:
		env = run.env or {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
		proc = startSandboxed(run.command, cwd, env, line.argv, limits, passFds=run.passFds)
		run.started()
		return waitForRun(proc, run.channel, timeout, capped, cancel, line.settings, line.argv[0])


def runOutcome(program, code, verdict, tail, line):
	"""The outcome of a run that ended: Exited, TimedOut, or NoResult (a verdict of the containment that the run is not an
	observation); NotStarted when bwrap did not report the command's end (line.status, BwrapStatus: its start failed, or it was
	killed; exit 0 is no exception, nothing would show that the command ran), when its program never started (startFailed), or,
	with a containment, when its scope never reported a start. line: the SandboxLine that ran. code: the exit code, None on the
	command's own timeout; verdict: cgroup_guard's Verdict or None (no containment). With a verdict the code is the one the shim
	reported."""
	if verdict is not None:
		if verdict.kind == cgroup_guard.NOT_STARTED:
			raise NotStarted(f"{program!r} didn't start in its scope: " + " | ".join(tail.strip().splitlines()[-2:])[:300])
		if verdict.kind == cgroup_guard.NO_RESULT:
			return NoResult(verdict.reason)
		code = verdict.code
	if code is None:
		return TimedOut()
	ended = line.status.commandEnded()
	if not ended or startFailed(code, tail, line.settings):
		why = "" if ended else "bwrap did not report that it ran to its end: "
		raise NotStarted(f"{program!r} didn't start (exit {code}): {why}" + " | ".join(tail.strip().splitlines()[-2:])[:300])
	return Exited(code)


class SandboxLine:
	"""What sandboxLine hands out: argv (the command as it runs inside), command (the bwrap line that runs it), settings
	(the gate_sandbox section it was built from) and status (the BwrapStatus the line names: whoever starts command passes
	status.passFds on, or bwrap starts nothing)."""

	def __init__(self, argv, command, settings, status):
		self.argv, self.command, self.settings, self.status = argv, command, settings, status


@contextlib.contextmanager
def sandboxLine(argv, cwd, env=None, writable=(), readable=(), protect=()):
	"""The one way a gate command gets into the sandbox: a SandboxLine for argv in cwd, valid while the block runs (its /tmp
	and the pinned launcher's copy are removed and its report pipe is closed at the end). runCommand runs it for the hooks' gates, driver/red_check.py for
	the red-check. The line is `coverage-gate --seccomp-exec <bwrap line>`: that binary adds the seccomp filter the Rust gates
	use (gate_sandbox seccomp_denied_syscalls) and becomes bwrap, so the process, its group and its exit code are bwrap's. It
	comes right before bwrap, after systemd-run and the shim of a containment, because the shim closes every descriptor that
	is not named to it and the filter is one. SandboxError when the sandbox can't be used and NotStarted when the program can't start: never a line
	without the sandbox or without the filter. The process that runs command must hold no secret in its own environment: bwrap stays the first
	process of the namespace, where the command can read /proc/1/environ."""
	argv = [os.path.expanduser(argv[0]), *argv[1:]]
	cwd = os.path.abspath(cwd)
	writable = [os.path.abspath(p) for p in writable]
	readable = [os.path.abspath(p) for p in readable if p]
	settings = wheels.mounted(homeconfig.load("gate_sandbox"), homeconfig.load("driver")["driver_wheels"])
	problem = startProblem(argv[0], cwd, env)
	if problem:
		raise NotStarted(problem)
	home = os.path.expanduser("~")
	checkSandbox(settings, home)
	roots = writable or [cwd]
	with contextlib.ExitStack() as stack:
		launcher = pinnedLauncher(stack, settings, home)
		tmpDir = stack.enter_context(commandTmp(roots[0], settings))
		status = stack.enter_context(contextlib.closing(BwrapStatus()))
		yield SandboxLine(argv, sandboxArgv(argv, cwd, env, roots, readable, settings, home, os.environ, protect, tmpDir,
			starter=(coverageGate(), SECCOMP_EXEC), statusFd=status.writeFd,
			**({} if launcher is None else {"launcher": launcher})), settings, status)


def runCommand(argv, cwd, env=None, timeout=None, writable=(), readable=(), protect=(), limits=None, ledgerWorkers=1,
		cancel=None, outputFile=None):
	"""A RunResult (outcome Exited or TimedOut, seconds, output tail; no public exit code). outputFile (a path, or None: nothing written): the whole
	output of a command that ended or timed out is written there as the command wrote it, for a caller whose message
	can only carry the tail; the output is read into memory whole either way (communicate), so the file has no limit
	of its own. Nothing is written when the call raises (NotStarted, DeadlineReached, Cancelled): no result names
	the file then. A leading ~ in the program is expanded; the whole
	process group is killed on timeout. Within a gate (startDeadline) the timeout is at most what is left of the
	deadline, and running out of it raises DeadlineReached instead of returning None. Runs in bwrap (sandboxArgv) with writable and readable put back;
	raises SandboxError rather than run unsandboxed, and NotStarted when the program can't start (checked
	before the run, and from bwrap's report and the result: runOutcome). limits (limitsPreexec) are set on the sandbox process itself,
	from numbers worked out by the caller on the host: a count taken inside the pid namespace would be too low.
	ledgerWorkers (default 1: one test process) are held in the machine-wide suite ledger while the command runs
	(suite_ledger.heldOrWarned, never waited for, failing open), so suites started meanwhile count its memory: the
	sandboxed command can't reach the ledger itself; 0 when the caller holds them (workerGrant, which a gate command
	that may start more than one process goes through: runGranted).
	cancel (a threading.Event, or None: no change at all): Cancelled when it is set before the start, and while the command
	runs it is looked at every gate_sandbox cancel_poll_seconds; once set, the process group is killed and Cancelled is
	raised (communicate), never an exit code or a timeout; the hold and the command's /tmp are released as on any exit.
	With a containment on (containment, cgroup_guard) the sandbox line runs in a scope of the shared slice and the run's
	outcome also comes from its report (runOutcome): a kill for memory is a NoResult, a scope that never started is
	NotStarted, never a run without the limits."""
	suite_ledger.raiseIfCancelled(cancel, argv[0])
	start = clock.now().timestamp()
	left = remaining()
	capped = False
	if left is not None:
		if left <= 0:
			raise deadlineError(argv[0])
		if timeout is None or left < timeout:
			timeout, capped = left, True
	cwd = os.path.abspath(cwd)
	with sandboxLine(argv, cwd, env, writable, readable, protect) as line:
		out, code, verdict = runSandboxed(containment(), line, cwd, limits, ledgerWorkers, timeout, capped, cancel)
		tail = out.decode("utf-8", "replace")[-4000:]
		outcome = runOutcome(line.argv[0], code, verdict, tail, line)
	if outputFile is not None:
		with open(outputFile, "wb") as f:
			f.write(out)
	return RunResult(outcome, clock.now().timestamp() - start, tail)


def runGranted(argv, mapping, cwd, env, timeout, key, runTimeout=None, cancel=None, **runArgs):
	"""The RunResult (workers, waited: the grant's) of one gate command run with the worker count the ledger grants it
	(workerGrant; mapping None: argv is expanded already) and runCommand(**runArgs: writable, readable, protect, limits,
	outputFile).
	timeout is the longest the command may take, which bounds the wait for the grant; runTimeout(workers), when given, is
	the timeout the run really gets once the count is known. waited: the grant started without room (Granted.waited).
	cancel goes to both the grant's wait and the run (Cancelled); without one neither call changes."""
	with workerGrant(argv, mapping, timeout, env=env, key=key, cancel=cancel) as granted:
		result = runCommand(granted.argv, cwd, env, runTimeout(granted.workers) if runTimeout else timeout,
			ledgerWorkers=granted.ledgerWorkers, **suite_ledger.cancelKwargs(cancel), **runArgs)
	return dataclasses.replace(result, workers=granted.workers, waited=granted.waited)


def commandEnv(langConfig, mapping):
	env = {k: str(v).format(**mapping) for k, v in (langConfig.get("env") or {}).items()}
	env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
	return env


def checkCommands(lang, langConfig):
	"""The language's optional "checks" in quality-gates.json, as [(argv, emptyOutput)]: more completion
	checks (format, lint) that the driver's local-merge node runs after `test`, the same way. An entry is an argv list like
	`test`, or {"argv": [...], "empty_output": true} when it passes only with exit 0 and no output (e.g.
	`gofmt -l`). ValueError naming the entry for any other shape: a malformed check never passes silently."""
	entries = langConfig.get("checks") or []
	if not isinstance(entries, list):
		raise ValueError(f"{lang}: \"checks\" must be a list")
	commands = []
	for i, entry in enumerate(entries):
		argv, emptyOutput = entry, False
		if isinstance(entry, dict):
			if set(entry) - {"argv", "empty_output"} or not isinstance(entry.get("empty_output", False), bool):
				raise ValueError(f"{lang}: checks[{i}] takes only \"argv\" and a boolean \"empty_output\"")
			argv, emptyOutput = entry.get("argv"), entry.get("empty_output", False)
		if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
			raise ValueError(f"{lang}: checks[{i}] needs a non-empty argv list of strings")
		commands.append((argv, emptyOutput))
	return commands


def reportPath(langConfig, report, reportDir):
	"""The file the coverage run wrote its report to, or None when there is none to read. Without `coverage_file` the
	report is the {report} file; with it, that path inside {report_dir}, resolved: the command ran in the sandbox and
	may have left a symlink, and this process reads outside it, so a path that resolves outside the directory, or to
	anything but a regular file, is no report."""
	name = langConfig.get("coverage_file")
	if name is None:
		return report if os.path.isfile(report) else None
	resolved, base = os.path.realpath(os.path.join(reportDir, name)), os.path.realpath(reportDir)
	return resolved if os.path.commonpath([resolved, base]) == base and os.path.isfile(resolved) else None


def measureCoverage(root, lang, langConfig, workDir, timeout, repo=None, protect=(), files=None, ran=None,
		outputFile=None):
	"""Runs the language's coverage command in root (the repo or a scratch copy of it); repo is the real
	checkout for `{repo}` in the config (shared virtualenvs); files: the language's changed paths, whose
	directories fill {changed_dirs} (module doc). (cover map or None, outcome, seconds, tail); the worker count the
	run had (runGranted) is appended to the list ran, when given; outputFile, when given, gets the command's whole
	output (runCommand).
	The report and coverage data go to a fresh temporary directory, not workDir: workDir is under
	.hook-only, which the sandboxed command must not write (gate state such as block counts lives there). {report} is a
	file in it, {report_dir} an empty directory in it (module doc)."""
	os.makedirs(workDir, exist_ok=True)
	out = tempfile.mkdtemp(prefix=f"qg-cov-{lang}-")
	try:
		report = os.path.join(out, f"coverage-{lang}.out")
		reportDir = os.path.join(out, "report")
		os.makedirs(reportDir)
		mapping = {"repo": repo or root, "root": root, "report": report, REPORT_DIR: reportDir}
		env = commandEnv(langConfig, mapping)
		env.setdefault("COVERAGE_FILE", os.path.join(out, f".coverage-{lang}"))
		cwd = os.path.join(root, langConfig.get("cwd", ""))
		readable = [repo] if repo and os.path.abspath(repo) != os.path.abspath(root) else []
		argv = expandCoverage(langConfig["coverage"], {**mapping, **KEEP_WORKERS}, changedDirs(root, cwd, files))
		result = runGranted(argv, None, cwd, env, timeout, "coverage", writable=[root, out], readable=readable,
			protect=protect, **({} if outputFile is None else {"outputFile": outputFile}))
		if ran is not None:
			ran.append(result.workers)
		reportFile = reportPath(langConfig, report, reportDir)
		if reportFile is None:
			return None, result.outcome, result.seconds, result.tail
		with open(reportFile, encoding="utf-8") as f:
			text = f.read()
	finally:
		shutil.rmtree(out, ignore_errors=True)
	if langConfig.get("coverage_format") == "gocover":
		cover = parseGoCover(text, goModule(cwd), langConfig.get("cwd", ""))
	else:
		cover = parseLcov(text, root, cwd)
	return cover, result.outcome, result.seconds, result.tail


def lastLines(tail, count):
	return " | ".join(tail.strip().splitlines()[-count:])[:300]


def truncate(lines, limit):
	"""Joins lines until the character limit, then says how many were left out."""
	out, used = [], 0
	for i, line in enumerate(lines):
		if used + len(line) + 1 > limit:
			out.append(f"... and {len(lines) - i} more")
			break
		out.append(line)
		used += len(line) + 1
	return "\n".join(out)


def ranges(numbers):
	"""[3, 4, 5, 9] -> "3-5, 9"."""
	numbers, parts, start = sorted(numbers), [], None
	for i, n in enumerate(numbers):
		if start is None:
			start = n
		if i + 1 == len(numbers) or numbers[i + 1] != n + 1:
			parts.append(str(start) if start == n else f"{start}-{n}")
			start = None
	return ", ".join(parts)
