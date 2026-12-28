#!/usr/bin/env python3
"""The one loader for the home settings in ~/.claude/config/, the directory it lives in.

Two kinds of files, each read in one place:
- values: config/home.json holds every default, one section per area (SECTIONS), tracked; a section's keys
  are documented by its own `_note_<key>` entries. config/local.json, never published (config/.gitignore), may override any value: the same sections, dicts merge recursively, anything else
  replaces: {"budget": {"budget_headroom_factor": 1.5}, "toolchains": {"tools": {"uv": "~/.local/bin/uv"}}}.
  Driver code reading home defaults directly bypasses this merge. Its runtimeValue reader accepts local
  overrides for driver_runtime_profiles, driver_opencode_command and driver_repair_model.
  Per value: local.json's when it is there and valid, else home.json's. Invalid (problems(), each
  {"key", "why"}): a key home.json doesn't have at that depth (keys starting with "_" are comments), a
  renamed section or key name (RENAMED_SECTIONS, RENAMED_KEYS: the why names the new one; there is no alias), a
  registry section, a section that isn't an object, a value of another type than home.json's (a number for
  a number, a list for a list, ...), a negative number where home.json's isn't, a fraction where home.json
  has a whole number, a value above its registry ceiling (CEILINGS: a gate deadline above its settings.json
  hook timeout). Broken JSON (or not an object) makes the whole file one problem: home.json for
  everything. An invalid value never raises: the reader gets home.json's value, and the wt-pane mod warns
  once per distinct problem (wt_controls.announceInvalid, a setting-invalid event); `homeconfig.py check`
  lists them and exits 1.
- local.json is not published (config/.gitignore); no environment variable switches it.
- registries: config/registry/<name>.json (REGISTRIES: environment variables, path-check rules, state kinds,
  events, the home conventions, the session logs), each with its own schema and readers; never overridden by
  local.json (a section of that name is a problem, ignored).
home.json itself (tracked, the defaults) is strict: broken JSON, a missing or unknown section, a value above its
ceiling is a ConfigError.
- repo settings (.claude/quality-gates.json "limits" and "languages", .claude/config/{default,local}.json
  "flow.target_branch"): read by their own readers on top of home settings; this module doesn't read
  quality-gates.json, but renamedKey() tells its reader an old key name.

source(section, dotted) says where a value comes from: "local", "home", or "home (local invalid)" when
local.json sets it (or a key above or below it) invalidly. loosened() lists the
safety-related values (SAFETY) a local.json override makes less strict: it never refuses one, the wt-pane
mod announces each distinct set once (wt_controls.announceLoosened, a setting-loosened event).

Environment variables: config/registry/env.json registers every variable home code reads or sets (who
provides it, its default, optionally its allowed values). env(name) is the one way to read one: the
variable's value, else the registry default; empty counts as unset; an unregistered name or a value outside
"allowed" raises ConfigError, so a typo never silently means the default.

Session logs: sessionLogs() is the one reader of config/registry/session-logs.json, the directories sessions
append log files to. It returns
the "paths" list or raises ConfigError, never an empty or partial list: the file missing or unreadable, not an
object, "paths" not a non-empty list, or an entry that isn't a plain relative directory path below a top-level
directory (two or more segments of letters, digits, ".", "_", "-"; no "." or ".." segment) or is listed twice.

Flow mode and target branch (the only readers; every hook, skill script and the wt-pane mod asks
these, in Python or through the CLI below):
- flowMode(root, recorded=None): "origin" (PR flow: branches start from and merge into origin's default
  branch) or "local" (the LangGraph driver's local merge uses the branch checked out in the main repository). root is any
  path inside a checkout, main or worktree. Precedence, first that applies:
    1. the topic record: <worktree>/.hook-only/flow-mode when root is in a linked worktree (a topic-specific
       mode record; `wt local on|off` changes only the main checkout's mode)
    2. the main checkout record: <main>/.hook-only/flow-mode (the parent of git's common dir; the wt-pane
       mod's `wt local on|off` writes it)
    3. the default, FLOW_DEFAULT (origin); also outside git
  Only hooks can write the records (.hook-only/), and no environment variable is a source: a repo's settings
  env can't choose or change the mode, not even while pytest runs (tests write the records, or replace
  FLOW_DEFAULT in-process). A record holding anything but "origin" or "local" (empty included), or a root that
  is no directory, is a ConfigError, never a default. recorded: the mode a run record kept (integration_mode);
  when given and different from the answer, a ConfigError.
- integrationBranch(root, mode=None): a linked worktree reads its .hook-only/target-branch record and raises
  ConfigError if it is missing, unreadable or its recorded ref has gone. The main checkout uses its currently
  checked-out branch (or origin/<branch> in origin mode); detached HEAD or a missing remote copy returns None.
- integrationBase(root): (the merge-base of HEAD with integrationBranch(root), or "" with why there is none):
  the base a topic's worktree is diffed against (scripts/base-ref.sh).

The config directory is this file's own (it lives in config/, so a sandbox that may read config/ reaches
loader and settings with hooks/ closed); only readingFrom (a tool that checks another tree's settings) moves it at
run time, for one block (tests replace configDir itself, or run a copy of the tree). Importers put config/ on sys.path relative to their own realpath, never through ~.
Results are cached per process and directory.

CLI (for shell scripts):
  homeconfig.py get <name> <dotted.key>   prints the value of a section or registry: plain for strings, JSON
                                          otherwise (3, 0.5, true, {...}); exit 1 with a message when the key
                                          is missing
  homeconfig.py check                     validates home.json and local.json; exit 1 listing each local problem
                                          (readers fall back to home.json for those)
  homeconfig.py session-logs              prints sessionLogs(), one path per line; exit 1 with the error
  homeconfig.py env <NAME>                prints the variable's value or its registry default (empty line
                                          for a null default); exit 1 with a message when the name is
                                          unregistered or the value is not allowed
  homeconfig.py flow-mode [<path>]        prints flowMode(<path>, default the working directory); exit 1
                                          with the error
  homeconfig.py integration-branch [<path>]
                                          prints integrationBranch(<path>); exit 1 with a message when
                                          there is none or on an error
"""
import contextlib
import copy
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
HOME = "home"
LOCAL = "local"
REGISTRY_DIR = "registry"
SECTIONS = ("budget", "flow", "quality", "prices", "toolchains", "gate_sandbox", "auto_merge_hold", "hooks", "security_gate", "lint_gate", "driver")
REGISTRIES = ("env", "path-refs", "state-registry", "events", "rules", "session-logs")
NAMES = SECTIONS + REGISTRIES
# Section names local.json rejects, each with the section to use instead.
RENAMED_SECTIONS = {"budget-defaults": "budget", "quality-defaults": "quality", "qg_sandbox": "gate_sandbox",
	"auto-merge-hold": "auto_merge_hold"}
# Key names local.json rejects (hooks/RULES.md C3: the unit in the name), as (rejected path, path to use)
# inside a section; "*" matches any key (a model id).
RENAMED_KEYS = (
	(("gate_sandbox", "coverage_landlock_sha256"), ("gate_sandbox", "landlock_launcher_sha256")),
	(("budget", "budget_headroom"), ("budget", "budget_headroom_factor")),
	(("budget", "estimate_window"), ("budget", "estimate_window_count")),
	(("budget", "queue_max_workers"), ("budget", "queue_workers_max")),
	(("quality", "marker_max_new"), ("quality", "marker_new_max")),
	(("quality", "developer_blocks"), ("quality", "developer_blocks_max")),
	(("quality", "hook_timeout_seconds"), ("quality", "hook_timeouts")),
	(("quality", "hook_timeouts", "mutate_request"), ("quality", "hook_timeouts", "mutate_request_seconds")),
	(("quality", "hook_timeouts", "review_handback"), ("quality", "hook_timeouts", "review_handback_seconds")),
	(("quality", "hook_timeouts", "developer_gate"), ("quality", "hook_timeouts", "developer_gate_seconds")),
	(("prices", "models", "*", "input"), ("prices", "models", "*", "input_usd_per_mtok")),
	(("prices", "models", "*", "output"), ("prices", "models", "*", "output_usd_per_mtok")),
	(("prices", "models", "*", "cache_write_5m"), ("prices", "models", "*", "cache_write_5m_usd_per_mtok")),
	(("prices", "models", "*", "cache_write_1h"), ("prices", "models", "*", "cache_write_1h_usd_per_mtok")),
	(("prices", "models", "*", "cache_read"), ("prices", "models", "*", "cache_read_usd_per_mtok")),
)
# Safety-related values and the change that loosens them: "shrink" = an entry of home.json is missing,
# "grow" = an entry home.json doesn't have, "change" = any entry differs (a dict), "replace" = a single value differs.
SAFETY = {
	("gate_sandbox", "bwrap_path"): "replace",
	("gate_sandbox", "landlock_launcher_sha256"): "replace",
	("gate_sandbox", "hide"): "shrink",
	("gate_sandbox", "hide_inside"): "shrink",
	("gate_sandbox", "protect"): "shrink",
	("gate_sandbox", "home_read"): "grow",
	("gate_sandbox", "home_write"): "grow",
	("gate_sandbox", "env_pass"): "grow",
	("gate_sandbox", "env_set"): "change",
	("gate_sandbox", "seccomp_denied_syscalls"): "shrink",
	("gate_sandbox", "seccomp_allowed_socket_families"): "grow",
	("gate_sandbox", "seccomp_opencode_also_denied_syscalls"): "shrink",
	("gate_sandbox", "seccomp_opencode_not_denied_syscalls"): "grow",
	("gate_sandbox", "seccomp_environment_also_denied_syscalls"): "shrink",
	("gate_sandbox", "seccomp_environment_not_denied_syscalls"): "grow",
	("driver", "driver_wheels"): "replace",
	("driver", "driver_coverage_gate_binary"): "replace",
	("driver", "driver_environment_profiles"): "change",
	("driver", "driver_environment_runner_files"): "shrink",
	("driver", "driver_red_check_landlock_python"): "replace",
	("lint_gate", "sandbox_read"): "change",
	("security_gate", "guarddog_recorded_rule_prefixes"): "grow",
	("security_gate", "guarddog_approved_wheels"): "change",
	("auto_merge_hold", "paths"): "shrink",
	("hooks", "agent_guard_project_config_paths"): "shrink",
	("hooks", "headless_claude_flags"): "shrink",
	("hooks", "worker_start_guarded_paths"): "shrink",
	("hooks", "public_check_verification_only"): "shrink",
	("hooks", "public_check_private_data"): "shrink",
	("hooks", "public_check_record_patterns"): "shrink",
	("hooks", "cgroup_guard"): "replace",
	("hooks", "cpu_reserve_count"): "replace",
	("hooks", "cgroup_memory_swap_max_bytes"): "replace",
	("hooks", "cgroup_root"): "replace",
	("hooks", "cgroup_systemd_path"): "replace",
	("hooks", "suite_default_profile"): "replace",
}
# Objects of strings where $HOME (or ${HOME}) means the person's home. load resolves it, so a value holds for every reader: most
# of them give their command another HOME, where a value that still said $HOME would name something else.
# hooks/lib/gate-runner-core sandbox.rs env_set is the reader of the Rust gates and does the same.
HOME_VALUES = (("gate_sandbox", "env_set"),)
HOME_NAMED = re.compile(r"\$(?:HOME\b|\{HOME\})")
# Values with an upper bound kept in a registry: the gate deadlines can't pass the settings.json ceiling of their
# hook registration (registry rules hook_ceilings_seconds, keyed like the deadlines).
CEILINGS = {("quality", "hook_timeouts"): ("rules", "hook_ceilings_seconds")}
ENV_SOURCES = ("system", "claude-code", "repo", "internal", "test")
FLOW_MODES = ("origin", "local")
FLOW_DEFAULT = "origin"  # a main checkout without a record works in the PR flow until `wt local on`
# hooks/lib/hookonly.py NAME: config/ can't import hooks/ (closed to a sandboxed caller such as base-ref.sh)
FLOW_RECORD = (".hook-only", "flow-mode")
TARGET_BRANCH_RECORD = (FLOW_RECORD[0], "target-branch")

_cache = {}


class ConfigError(Exception):
	pass


def archivePath(mainDir, topic):
	"""<main>/.hook-only/archive/<topic>: the archived runs of a topic (a directory)."""
	return os.path.join(str(mainDir), FLOW_RECORD[0], "archive", topic)


def configDir():
	return HERE


@contextlib.contextmanager
def readingFrom(directory):
	"""Inside the block every reader takes its files from directory (configDir is replaced and the cache is keyed
	by it, so two directories never mix); the previous configDir is back when the block ends, by return or by error."""
	global configDir
	previous = configDir
	configDir = lambda: str(directory)  # noqa: E731  (the seam the tests replace too)
	try:
		yield
	finally:
		configDir = previous


def path(name):
	"""The file that holds name: home.json for a section (and HOME), registry/<name>.json for a registry,
	local.json for LOCAL."""
	if name in REGISTRIES:
		return os.path.join(configDir(), REGISTRY_DIR, f"{name}.json")
	if name in SECTIONS or name == HOME:
		return os.path.join(configDir(), f"{HOME}.json")
	if name == LOCAL:
		return os.path.join(configDir(), "local.json")
	raise ConfigError(f"unknown home settings name {name!r}; known: {', '.join(NAMES)}")


def where(name):
	"""How a message names a section or registry: the file, plus the section in home.json."""
	return f"{path(name)} section {name!r}" if name in SECTIONS else path(name)


def _readJson(file):
	try:
		with open(file, encoding="utf-8") as f:
			return json.load(f)
	except ValueError as error:
		raise ConfigError(f"{file}: not valid JSON ({error})") from error


def _home():
	key = ("home", configDir())
	if key not in _cache:
		file = path(HOME)
		data = _readJson(file)
		if not isinstance(data, dict):
			raise ConfigError(f"{file}: must be a JSON object of sections")
		missing = [s for s in SECTIONS if not isinstance(data.get(s), dict)]
		if missing:
			raise ConfigError(f"{file}: section(s) {', '.join(missing)} missing or not an object")
		unknown = [s for s in data if not s.startswith("_") and s not in SECTIONS]
		if unknown:
			raise ConfigError(f"{file}: unknown section(s) {', '.join(unknown)} (known: {', '.join(SECTIONS)})")
		for (section, key), _registry in CEILINGS.items():
			for leaf, value in (data[section].get(key) or {}).items():
				why = None if leaf.startswith("_") else _aboveCeiling((section, key, leaf), value)
				if why:
					raise ConfigError(f"{file}: {section}.{key}.{leaf} {why}")
		_cache[key] = data
	return _cache[key]


def _registry(name):
	key = ("registry", configDir(), name)
	if key not in _cache:
		_cache[key] = _readJson(path(name))
	return _cache[key]


def _matches(pattern, parts):
	return len(pattern) == len(parts) and all(p in ("*", q) for p, q in zip(pattern, parts))


def _spell(parts, like):
	"""The new path, its "*" segments filled in from the old path the person wrote."""
	return ".".join(q if p == "*" else p for p, q in zip(like, parts)) if len(like) == len(parts) else ".".join(like)


def renamedKey(parts):
	"""The new dotted name of an old (renamed) key path, a tuple starting with the section, or None.
	Also matches an old leaf under its new parent (hook_timeouts.mutate_request)."""
	parts = tuple(parts)
	for old, new in RENAMED_KEYS:
		if _matches(old, parts):
			return _spell(parts, new)
		if len(old) == len(parts) and old[-1] == parts[-1] and _matches(new[:-1], parts[:-1]):
			return _spell(parts[:-1] + (new[-1],), new)
	return None


def _local():
	"""(the valid part of local.json, its problems); ({}, []) without the file (module doc)."""
	key = ("local", configDir())
	if key not in _cache:
		file = path(LOCAL)
		problems = []
		try:
			local = _readJson(file) if os.path.exists(file) else {}
		except ConfigError as error:
			local, problems = {}, [{"key": "local.json", "why": str(error).replace(f"{file}: ", "")}]
		if not isinstance(local, dict):
			local, problems = {}, [{"key": "local.json", "why": "not a JSON object of sections"}]
		home = _home()
		valid = {}
		for section, override in local.items():
			if section.startswith("_"):
				continue
			if section in REGISTRIES:
				problems.append({"key": section, "why": f"a registry ({REGISTRY_DIR}/{section}.json), not a value"})
			elif section in RENAMED_SECTIONS:
				problems.append({"key": section, "why": f"renamed to {RENAMED_SECTIONS[section]}"})
			elif section not in SECTIONS:
				problems.append({"key": section, "why": "no such section in home.json"})
			elif not isinstance(override, dict):
				problems.append({"key": section, "why": "a section must be an object"})
			else:
				valid[section] = _validated(override, home[section], (section,), problems)
		_cache[key] = (valid, problems)
	return _cache[key]


def _category(value):
	if isinstance(value, bool):
		return "boolean"
	if isinstance(value, (int, float)):
		return "number"
	return {str: "string", list: "list", dict: "object"}.get(type(value), "null")


def _invalid(value, base):
	"""Why value can't replace home.json's base value, or None (module doc)."""
	if base is None:
		return None
	want, got = _category(base), _category(value)
	if want != got:
		article = lambda word: ("an " if word[0] in "aeiou" else "a ") + word
		return f"{article(got)} where home.json has {article(want)}"
	if want == "number":
		if not math.isfinite(value):
			return "not a finite number"
		if base >= 0 and value < 0:
			return "below 0"
		if isinstance(base, int) and not float(value).is_integer():
			return "not a whole number"
	return None


def _aboveCeiling(parts, value):
	"""Why value passes its registry ceiling (CEILINGS), or None."""
	bound = CEILINGS.get(parts[:-1])
	if bound is None or isinstance(value, bool) or not isinstance(value, (int, float)):
		return None
	ceilings = _registry(bound[0]).get(bound[1]) or {}
	if parts[-1] not in ceilings:
		return f"has no ceiling in {path(bound[0])} {bound[1]}"
	if value > ceilings[parts[-1]]:
		return f"above its settings.json ceiling {ceilings[parts[-1]]} s ({REGISTRY_DIR}/{bound[0]}.json {bound[1]})"
	return None


def _validated(override, base, at, problems):
	"""The keys of override that may replace base's, recursively; every other one appended to problems."""
	out = {}
	for k, v in override.items():
		if k.startswith("_"):
			continue
		parts = at + (k,)
		if at == ("driver", "driver_runtime_profiles") and k in base and isinstance(v, dict):
			# Names are supplied per installation. The driver validates references and capabilities before launch.
			out[k] = copy.deepcopy(v)
		elif not isinstance(base, dict) or k not in base:
			problems.append(_unknownKey(parts))
		elif isinstance(v, dict) and isinstance(base[k], dict):
			inner = _validated(v, base[k], parts, problems)
			if inner:  # nothing valid inside: local sets nothing there
				out[k] = inner
		else:
			_setLeaf(out, k, v, base[k], parts, problems)
	return out


def _unknownKey(parts):
	new = renamedKey(parts)
	return {"key": ".".join(parts), "why": f"renamed to {new}" if new else "no such key in home.json"}


def _setLeaf(out, k, v, base, parts, problems):
	why = _invalid(v, base) or _aboveCeiling(parts, v)
	if why:
		problems.append({"key": ".".join(parts), "why": why})
	else:
		out[k] = v


def problems():
	"""The invalid parts of local.json, each {"key", "why"}: readers use home.json's values for them."""
	return copy.deepcopy(_local()[1])


def _merge(base, override):
	out = copy.deepcopy(base)
	for k, v in override.items():
		if k.startswith("_"):
			continue
		out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
	return out


def registryItem(name, key, item):
	"""A fresh copy of registry name's [key][item] alone, None when [key] has no such item: for a lookup made often,
	where copying the whole registry each time (load) costs far more than the lookup. Registries only (ConfigError for
	any other name): a section or local.json is read through load, which merges and validates them."""
	if name not in REGISTRIES:
		raise ConfigError(f"registryItem reads a registry ({', '.join(REGISTRIES)}), not {name!r}")
	return copy.deepcopy(_registry(name)[key].get(item))


def _homeResolved(name, section):
	"""section (a fresh copy) with the person's home in its HOME_VALUES."""
	home = os.path.expanduser("~")
	for owner, key in HOME_VALUES:
		if owner == name and isinstance(section.get(key), dict):
			section[key] = {k: HOME_NAMED.sub(lambda _: home, v) if isinstance(v, str) else v for k, v in section[key].items()}
	return section


def load(name, defaultsOnly=False):
	"""A section of home.json with local.json's valid section of that name merged in (defaultsOnly: home.json's
	alone) and the person's home put in (HOME_VALUES), or a registry as it is; a fresh copy each call."""
	if name in REGISTRIES:
		return copy.deepcopy(_registry(name))
	if name not in SECTIONS:
		if name in RENAMED_SECTIONS:
			raise ConfigError(f"home settings {name!r} is now the section {RENAMED_SECTIONS[name]!r} of {path(HOME)}")
		raise ConfigError(f"unknown home settings name {name!r}; known: {', '.join(NAMES)}")
	return _homeResolved(name, _merge(_home()[name], {} if defaultsOnly else _local()[0].get(name) or {}))


def get(name, dotted, defaultsOnly=False):
	"""One value by dotted key; KeyError naming the key and file when it is missing."""
	value = load(name, defaultsOnly)
	for part in dotted.split("."):
		if not isinstance(value, dict) or part not in value:
			raise KeyError(f"no key {dotted!r} in {where(name)}")
		value = value[part]
	return value


# A session log path segment (sessionLogs): no glob character a git pathspec would expand, no space a shell line splits.
_LOG_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")


def sessionLogs():
	"""The session log directories (module doc, "Session logs"); ConfigError naming the file and the first problem."""
	file = path("session-logs")
	try:
		data = _registry("session-logs")
	except OSError as error:
		raise ConfigError(f"{file}: can't read the session logs ({error})") from error
	logs = data.get("paths") if isinstance(data, dict) else None
	if not isinstance(logs, list) or not logs:
		raise ConfigError(f"{file}: \"paths\" must be a non-empty list of directory paths")
	for log in logs:
		parts = log.split("/") if isinstance(log, str) else []
		if len(parts) < 2 or any(p in (".", "..") or not _LOG_SEGMENT.fullmatch(p) for p in parts):
			raise ConfigError(f"{file}: {log!r} is not a plain relative directory path below a top-level directory")
	if len(set(logs)) != len(logs):
		raise ConfigError(f"{file}: a path is listed twice in {logs}")
	return list(logs)


def source(name, dotted):
	"""Where a section value comes from: "local" when a valid local.json value sets it (or a dict above it),
	"home (local invalid)" when local.json sets it, or a key above or below it, invalidly, else "home"."""
	if name not in SECTIONS:
		raise ConfigError(f"source() is for home.json sections; {name!r} is not one")
	get(name, dotted)  # the key exists
	node = _local()[0].get(name) or {}
	for part in dotted.split("."):
		if not isinstance(node, dict) or part not in node:
			break
		node = node[part]
	else:
		return "local"
	full = f"{name}.{dotted}"
	related = [p for p in _local()[1] if p["key"] == "local.json" or p["key"] == full
		or full.startswith(p["key"] + ".") or p["key"].startswith(full + ".")]
	return "home (local invalid)" if related else "home"


def _loosening(rule, home, effective):
	"""What the effective value gives up against home.json's, as text, or None."""
	if rule == "replace":
		return f"replaces {home!r} with {effective!r}" if home != effective else None
	if rule == "change":
		home, effective = home or {}, effective or {}
		changed = sorted(k for k in set(home) | set(effective) if home.get(k) != effective.get(k))
		return f"changes {', '.join(changed)}" if changed else None
	homeItems = {json.dumps(x): x for x in home or []}
	effectiveItems = {json.dumps(x): x for x in effective or []}
	if rule == "shrink":
		given, verb = [homeItems[k] for k in homeItems.keys() - effectiveItems.keys()], "removes"
	else:
		given, verb = [effectiveItems[k] for k in effectiveItems.keys() - homeItems.keys()], "adds"
	return f"{verb} {', '.join(sorted(map(str, given)))}" if given else None


def loosened():
	"""The safety-related values local.json makes less strict than home.json (SAFETY), each
	{"key", "home", "effective", "change"}; [] when none. Never raises for a loosening: it is allowed."""
	out = []
	for (section, key), rule in SAFETY.items():
		home = load(section, defaultsOnly=True).get(key)
		effective = load(section).get(key)
		change = _loosening(rule, home, effective)
		if change:
			out.append({"key": f"{section}.{key}", "home": home, "effective": effective, "change": change})
	return out


def _envEntry(name):
	"""config/registry/env.json's entry for <name>, checked; ConfigError when it isn't registered or is malformed."""
	registry = load("env")
	entry = registry.get(name) if not name.startswith("_") else None
	if not isinstance(entry, dict):
		raise ConfigError(f"environment variable {name!r} is not registered in {path('env')}")
	if entry.get("source") not in ENV_SOURCES:
		raise ConfigError(f"{path('env')}: {name}.source must be one of {', '.join(ENV_SOURCES)}")
	allowed = entry.get("allowed")
	if allowed is not None and (not isinstance(allowed, list) or entry.get("default") not in allowed):
		raise ConfigError(f"{path('env')}: {name}.allowed must be a list containing its default")
	if entry.get("source") == "repo" and entry.get("default") is None:
		raise ConfigError(f"{path('env')}: {name} is repo-provided and needs a default")
	return entry


def env(name):
	"""The variable's value, else its registry default (module doc); empty counts as unset."""
	entry = _envEntry(name)
	value = os.environ.get(name) or entry.get("default")
	allowed = entry.get("allowed")
	if allowed is not None and value not in allowed:
		raise ConfigError(f"environment variable {name}={value!r} is not allowed "
			f"(allowed: {', '.join(map(str, allowed))}; {path('env')})")
	return value


def _git(root, *args):
	"""git's stdout, stripped, or None when it fails (not a repository, a missing ref)."""
	try:
		result = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True)  # local reads only
	except OSError:
		return None
	return result.stdout.strip() if result.returncode == 0 else None


def _checkouts(root, reader=None):
	"""(the linked worktree holding root or None, the main checkout or None); (None, None) outside git."""
	read = reader or _git
	out = read(root, "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir", "--git-common-dir")
	lines = out.splitlines() if out else []
	if len(lines) != 3:
		return None, None
	top, gitDir, common = (os.path.realpath(line) for line in lines)
	return (top if gitDir != common else None), os.path.dirname(common)


def _record(checkout):
	"""The mode a checkout's flow-mode record holds, or None without the file; ConfigError for anything else."""
	if checkout is None:
		return None
	file = os.path.join(checkout, *FLOW_RECORD)
	try:
		with open(file, encoding="utf-8") as f:
			value = f.read().strip()
	except FileNotFoundError:
		return None
	except OSError as error:
		raise ConfigError(f"{file}: can't read the flow mode ({error})") from error
	if value not in FLOW_MODES:
		raise ConfigError(f"{file}: flow mode {value!r} is not one of {', '.join(FLOW_MODES)}")
	return value


def _mainMode(main):
	"""The main checkout's mode: its record, else FLOW_DEFAULT."""
	return _record(main) or FLOW_DEFAULT


def flowMode(root, recorded=None, *, reader=None):
	"""The flow mode of the checkout holding root (module doc: precedence and errors)."""
	if not os.path.isdir(root):
		raise ConfigError(f"flow mode of {root}: no such directory")
	topic, main = _checkouts(root, reader)
	mode = _record(topic) or _mainMode(main)
	if recorded is not None and recorded != mode:
		raise ConfigError(f"the run record says {recorded!r} but the checkout {root} is in {mode} mode")
	return mode


def _refExists(root, ref):
	return _git(root, "rev-parse", "-q", "--verify", ref) is not None


def _targetName(root, name, source):
	if (not isinstance(name, str) or not name or "\x00" in name or name.startswith("-")
			or _git(root, "check-ref-format", "--branch", name) != name):
		raise ConfigError(f"{source}: invalid flow.target_branch name {name!r}")
	return name


def _repoConfigPlaceholder(root, directory):
	"""Only an untracked sandbox stub may stand in for absent repo settings."""
	try:
		if os.path.islink(os.path.dirname(directory)) or not stat.S_ISREG(os.lstat(directory).st_mode):
			return False
	except OSError:
		return False
	sys.path.insert(0, os.path.join(os.path.dirname(HERE), "scripts"))
	try:
		from sandbox_placeholder import isPlaceholder
	finally:
		sys.path.pop(0)
	if not isPlaceholder(directory):
		return False
	relative = os.path.relpath(directory, root)
	return (_git(root, "-c", "core.fsmonitor=false", "ls-files", "--", relative) == ""
		and _git(root, "ls-tree", "HEAD", "--", relative) == "")


def _targetNames(root, file):
	try:
		settings = _readJson(file)
	except FileNotFoundError:
		return None
	except OSError as error:
		raise ConfigError(f"{file}: cannot read flow.target_branch ({error})") from error
	if not isinstance(settings, dict) or not isinstance(settings.get("flow", {}), dict):
		raise ConfigError(f"{file}: flow.target_branch must be in a JSON object")
	flow = settings.get("flow", {})
	if "target_branch" not in flow:
		return None
	names = flow["target_branch"]
	if not isinstance(names, list) or not names:
		raise ConfigError(f"{file}: flow.target_branch must be a non-empty list of branch names")
	return list(dict.fromkeys(_targetName(root, name, file) for name in names))


def _targetRef(name, mode):
	if mode == "local":
		return f"refs/heads/{name}"
	if mode == "origin":
		return f"refs/remotes/origin/{name}"
	raise ConfigError(f"flow mode {mode!r} is not one of {', '.join(FLOW_MODES)}")


def _targetLayers(main):
	repoConfig = os.path.join(main, ".claude", "config")
	layers = (path(LOCAL), path(HOME))
	if not _repoConfigPlaceholder(main, repoConfig):
		layers = (os.path.join(repoConfig, "local.json"), os.path.join(repoConfig, "default.json"), *layers)
	return layers


def targetBranch(root, argument=None, mode=None):
	"""Resolve a new topic's bare target branch from the main checkout."""
	topic, main = _checkouts(root)
	if main is None or topic is not None:
		raise ConfigError(f"{root}: resolve the target branch from the main checkout")
	mode = flowMode(main) if mode is None else mode
	layers = _targetLayers(main)
	configured = [(file, _targetNames(main, file)) for file in layers]
	candidates = [("argument", [_targetName(main, argument, "argument")])] if argument is not None else []
	candidates.extend(configured)
	for source, names in candidates:
		if names is None:
			continue
		refs = [(name, _targetRef(name, mode)) for name in names]
		existing = [name for name, ref in refs if _refExists(main, ref)]
		if len(existing) == 1:
			return existing[0]
		if not existing:
			raise ConfigError(f"{source}: no target branch found for flow.target_branch ({', '.join(ref for _, ref in refs)})")
		raise ConfigError(f"{source}: multiple target branches for flow.target_branch ({', '.join(existing)}); "
			f"choose one in {', '.join(layers)} or give new-worktree a target")
	raise ConfigError(f"{path(HOME)}: missing flow.target_branch")


def recordTargetBranch(root, name):
	"""Create a linked worktree's target record exclusively and atomically."""
	topic, main = _checkouts(root)
	if topic is None or main is None:
		raise ConfigError(f"{root}: target records belong to a linked topic worktree")
	name = _targetName(main, name, "target branch")
	mode = flowMode(root)
	ref = _targetRef(name, mode)
	if not _refExists(main, ref):
		raise ConfigError(f"target branch {name!r} does not exist ({ref})")
	file = os.path.join(topic, *TARGET_BRANCH_RECORD)
	directory = os.path.dirname(file)
	os.makedirs(directory, exist_ok=True)
	fd, temporary = tempfile.mkstemp(prefix=".target-branch.", dir=directory)
	try:
		with os.fdopen(fd, "w", encoding="utf-8") as stream:
			stream.write(name + "\n")
			stream.flush()
			os.fsync(stream.fileno())
		os.link(temporary, file)
	finally:
		try:
			os.unlink(temporary)
		except FileNotFoundError:
			pass
	return file


def integrationBranch(root, mode=None):
	"""A linked worktree's recorded target, or the main checkout's current branch, in mode."""
	mode = mode or flowMode(root)
	if mode not in FLOW_MODES:
		raise ConfigError(f"flow mode {mode!r} is not one of {', '.join(FLOW_MODES)}")
	topic, main = _checkouts(root)
	if main is None:
		return None
	if topic is None:
		branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
		if branch is None:
			return None
		if mode == "local":
			return branch if _refExists(root, f"refs/heads/{branch}") else None
		return f"origin/{branch}" if _refExists(root, f"refs/remotes/origin/{branch}") else None
	file = os.path.join(topic, *TARGET_BRANCH_RECORD)
	try:
		with open(file, encoding="utf-8") as stream:
			branch = stream.read().strip()
	except OSError as error:
		raise ConfigError(f"{file}: target branch record is missing or unreadable ({error})") from error
	branch = _targetName(main, branch, file)
	ref = _targetRef(branch, mode)
	if not _refExists(main, ref):
		raise ConfigError(f"{file}: recorded target {branch!r} no longer exists ({ref})")
	return f"origin/{branch}" if mode == "origin" else branch

def integrationBase(root):
	"""(merge-base of HEAD with the topic's recorded target or "", why there is none)."""
	branch = integrationBranch(root)
	if branch is None:
		return "", "no target branch"
	base = _git(root, "merge-base", "HEAD", branch) or ""
	return base, "" if base else f"no merge-base with {branch}"


def check():
	"""Raises ConfigError when home.json is broken, or listing local.json's problems (readers still run on
	home.json's values for those)."""
	found = _local()[1]
	if found:
		raise ConfigError(f"{path(LOCAL)}: " + "; ".join(f"{p['key']} invalid ({p['why']})" for p in found)
			+ " — readers use the home.json value for each")


def main(argv):
	try:
		if len(argv) == 3 and argv[0] == "get":
			value = get(argv[1], argv[2])
			print(value if isinstance(value, str) else json.dumps(value))
		elif argv == ["session-logs"]:
			print("\n".join(sessionLogs()))
		elif len(argv) == 2 and argv[0] == "env":
			value = env(argv[1])
			print("" if value is None else value)
		elif len(argv) in (1, 2) and argv[0] == "flow-mode":
			print(flowMode(argv[1] if len(argv) == 2 else os.getcwd()))
		elif len(argv) in (2, 3) and argv[0] == "target-branch":
			print(targetBranch(argv[1], argv[2] if len(argv) == 3 else None))
		elif len(argv) == 3 and argv[0] == "record-target-branch":
			print(recordTargetBranch(argv[1], argv[2]))
		elif len(argv) in (1, 2) and argv[0] == "integration-branch":
			root = argv[1] if len(argv) == 2 else os.getcwd()
			mode = flowMode(root)
			branch = integrationBranch(root, mode)
			if branch is None:
				missing = "no current branch" if mode == "local" else "no origin copy of the current branch"
				print(f"homeconfig: no target branch in {root} ({mode} mode: {missing})", file=sys.stderr)
				return 1
			print(branch)
		elif argv == ["check"]:
			check()
			print(f"ok: {path(LOCAL)}" if os.path.exists(path(LOCAL)) else f"ok: no {path(LOCAL)}")
		else:
			print("usage: homeconfig.py get <name> <dotted.key> | session-logs | env <NAME> | flow-mode [<path>] | "
				"integration-branch [<path>] | target-branch <path> [<target>] | record-target-branch <worktree> <target> | check", file=sys.stderr)
			return 2
	except KeyError as error:
		print(f"homeconfig: {error.args[0]}", file=sys.stderr)
		return 1
	except (ConfigError, OSError) as error:
		print(f"homeconfig: {error}", file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
