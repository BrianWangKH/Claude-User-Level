#!/usr/bin/env python3
"""Generator of new home artifacts that follow hooks/RULES.md from the first line.

  new-artifact.py [--root DIR] hook <name> --role <dir> --event <Event> [--matcher <m>] --policy guard|record --kind rule|flow
                  [--who <sessions>] [--summary <text>] [--settings <homeconfig name>]
      writes hooks/<dir>/<name>.py (<dir>: one of the hook role directories of hooks/lib/homepath.py: guards,
      gates, budget, worker; input through hookio, root from CLAUDE_PROJECT_DIR, settings through
      homeconfig, the guard or record failure policy) and hooks/tests/test_<name>.py (hooks/tests/ is not included in the public version; a skeleton that
      runs it in a scratch checkout with its own HOME), then prints the settings.json fragment to paste
      (onFailure "block" for a guard on an event where it has an effect).
  new-artifact.py [--root DIR] state <kind> --component <dir> --format json|jsonl --writer <file>
                  [--file <pattern>] [--retention <rule>] [--strict] [--multi-writer] [--location home]
      registers a state kind (schema 1) in config/registry/state-registry.json; write it with statefile.write.
      --location home (hooks/RULES.md S1): home-level state no checkout owns, in <home>/state/<component>/,
      written and read with root None; never --strict.
      --multi-writer (hooks/RULES.md S9): more than one program writes the file, each read-modify-write
      under statefile.locked; the registry's "lock" is the file pattern plus ".lock" (S3).
  new-artifact.py [--root DIR] event <name> --data <key,key,...>
      registers an event name and its data keys in config/registry/events.json; write it with eventlog.emit.
Nothing is overwritten: an existing file, kind or event is an error (exit 1). Usage errors exit 2.
It never runs tests (hooks/RULES.md T7): run the new test file yourself.
"""

import argparse
import json
import os
import re
import string
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402

SETTINGS = "rules"
HOOK_NAME = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$")
KEBAB = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
EVENT_NAME = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)+$")
DATA_KEY = re.compile(r"^[a-z][a-z0-9_]*$")
NO_FAILURE_EFFECT = ("Stop", "SubagentStop")
# The hooks/ directories a generated hook may go into: the role directories that hold hooks (not lib, tools).
HOOK_ROLES = tuple(r for r in homepath.ROLE_DIRS if r not in ("lib", "tools"))

HOOK = string.Template('''#!/usr/bin/env python3
"""${event}(${matcher}) [${who}]: ${summary}

Reads: the hook input (stdin JSON)${reads}.
Writes: nothing yet (state only through statefile.write, events through eventlog.emit).
Output: ${output}
Fails: ${fails}
Kind: ${kind} — ${kindWhy}
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import hookio  # noqa: E402

NAME = "${name}"
POLICY = "${policy}"
SETTINGS = ${settings}


def setting(key):
	"""One value of this hook's settings file (hooks/RULES.md H5: numbers live in config, not in code)."""
	if SETTINGS is None:
		raise homeconfig.ConfigError(f"{NAME}: no settings file declared (new-artifact.py --settings)")
	return homeconfig.get(SETTINGS, key)


def main(hook):
	"""None lets the action go ahead; return hookio.refuse, hookio.context or hookio.warnUser to say more."""
	if hook.event != "${event}":
		return None
	return None


if __name__ == "__main__":
	sys.exit(hookio.run(NAME, main, POLICY))
''')

TEST = string.Template('''"""${name}.py: ${event} hook, ${policy} policy. Skeleton written by hooks/tools/new-artifact.py: add the
hook's own cases.

Run (from the home root): uv run --offline --no-project --with pytest python -m pytest hooks/tests/test_${snake}.py -q -p no:cacheprovider
"""

import json
import os
import subprocess
import sys

HOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "${role}", "${name}.py")


def runHook(raw, checkout):
	"""The hook in a scratch checkout with its own HOME (hooks/RULES.md T2)."""
	env = {**os.environ, "CLAUDE_PROJECT_DIR": str(checkout), "HOME": str(checkout / "home")}
	return subprocess.run([sys.executable, HOOK], input=raw, capture_output=True, text=True, timeout=60, env=env)


def test_${snake}_says_nothing_about_an_ordinary_event(tmp_path):
	result = runHook(json.dumps({"hook_event_name": "${event}", "session_id": "s"}), tmp_path)
	assert result.returncode == 0, result.stderr
	assert result.stdout.strip() == ""


def test_${snake}_fails_${fails_word}_on_input_it_cannot_read(tmp_path):
	result = runHook("not json", tmp_path)
${fail_assert}
''')

GUARD_ASSERT = """	assert result.returncode == 2, result.stderr
	assert "blocked (fail closed)" in result.stderr
"""
RECORD_ASSERT = """	assert result.returncode == 0, result.stderr
	assert "record-keeping failed" in json.loads(result.stdout)["systemMessage"]
"""


KIND_WHY = {
	"rule": "stands above the agent: decides, refuses or records; replace this with the hook's own reason.",
	"flow": "acts in place of the agent: runs steps; replace this with the hook's own reason.",
}


class GeneratorError(Exception):
	pass


def outputText(policy):
	if policy == "guard":
		return "hookio.refuse(event, reason) to block; None lets the action go ahead."
	return "None, or hookio.context / hookio.warnUser; it never blocks."


def failsText(policy):
	if policy == "guard":
		return (
			"closed — a guard that can't decide refuses (hookio guard policy; settings onFailure: block "
			"covers a hook that can't start or times out)."
		)
	return (
		"open — record-keeping: the action goes ahead and the person is told once per distinct error "
		"(hookio record policy)."
	)


def refuseExisting(*paths):
	for path in paths:
		if path.exists():
			raise GeneratorError(f"{path} exists; nothing written")


def newHook(root, name, trigger, policy, who, summary, settingsName, role, kind):
	event, matcher = trigger
	if not HOOK_NAME.match(name):
		raise GeneratorError(f"hook name {name!r}: kebab-case with at least two words (hooks/RULES.md H1)")
	if settingsName is not None and settingsName not in homeconfig.NAMES:
		raise GeneratorError(f"--settings {settingsName!r} is not a home settings file ({', '.join(homeconfig.NAMES)})")
	if policy == "guard" and event not in homeconfig.get(SETTINGS, "guard_events"):
		raise GeneratorError(f"a guard on {event} can't refuse anything; use --policy record")
	snake = name.replace("-", "_")
	if role not in HOOK_ROLES:
		raise GeneratorError(f"--role {role!r}: one of {', '.join(HOOK_ROLES)} (hooks/lib/homepath.py)")
	hookPath = root / "hooks" / role / f"{name}.py"
	testPath = root / "hooks" / "tests" / f"test_{snake}.py"
	refuseExisting(hookPath, testPath)
	if kind is None:
		raise GeneratorError("--kind rule|flow is required: a hook states its kind (hooks/RULES.md H14)")
	fields = {
		"name": name,
		"role": role,
		"event": event,
		"matcher": matcher or "*",
		"policy": policy,
		"who": who,
		"summary": summary,
		"snake": snake,
		"output": outputText(policy),
		"fails": failsText(policy),
		"kind": kind,
		"kindWhy": KIND_WHY[kind],
		"reads": f", settings {settingsName} (homeconfig)" if settingsName else "",
		"settings": json.dumps(settingsName) if settingsName else "None",
		"fails_word": "closed" if policy == "guard" else "open",
		"fail_assert": (GUARD_ASSERT if policy == "guard" else RECORD_ASSERT).rstrip("\n"),
	}
	hookPath.parent.mkdir(parents=True, exist_ok=True)
	testPath.parent.mkdir(parents=True, exist_ok=True)
	hookPath.write_text(HOOK.substitute(fields), encoding="utf-8")
	testPath.write_text(TEST.substitute(fields), encoding="utf-8")
	return [hookPath, testPath], settingsFragment(name, event, matcher, policy, role)


def settingsFragment(name, event, matcher, policy, role):
	command = {
		"type": "command",
		"command": homeconfig.get("hooks", "hook_command").replace("{role}", role).replace("{name}", name),
	}
	if policy == "guard" and event not in NO_FAILURE_EFFECT:
		command["onFailure"] = "block"
	entry = {"matcher": matcher, "hooks": [command]} if matcher else {"hooks": [command]}
	return {"hooks": {event: [entry]}}


def registryUpdate(root, name, section, key, value):
	"""Add one entry to a registry file in root/config/registry; GeneratorError when the key exists."""
	path = root / "config" / homeconfig.REGISTRY_DIR / f"{name}.json"
	data = json.loads(path.read_text(encoding="utf-8"))
	if key in data[section]:
		raise GeneratorError(f"{key!r} is already in {path}; nothing written")
	data[section][key] = value
	path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
	return path


def newState(root, kind, component, fileFormat, writer, pattern, retention, strict, multiWriter=False, location=None):
	if not KEBAB.match(kind) or not KEBAB.match(component):
		raise GeneratorError("state kind and component: kebab-case (hooks/RULES.md S3)")
	if location and strict:
		raise GeneratorError("a home kind is never strict: hook-read-only/ is a checkout's (hooks/RULES.md S1, S11)")
	pattern = pattern or ("{id}.json" if fileFormat == "json" else "log.jsonl")
	if pattern.startswith(".") or not pattern.endswith(f".{fileFormat}"):
		raise GeneratorError(
			f"file pattern {pattern!r}: no leading dot, extension .{fileFormat} (hooks/RULES.md S3, S4)"
		)
	entry = {
		"component": component,
		"file_pattern": pattern,
		"format": fileFormat,
		"schema": 1,
		"writer": writer,
		"multi_writer": multiWriter,
		"retention": retention,
		"strict": strict,
	}
	if multiWriter:
		entry["lock"] = f"{pattern}.lock"
	if location:
		entry["location"] = location
	return registryUpdate(root, "state-registry", "kinds", kind, entry)


def newEvent(root, name, dataKeys):
	if not EVENT_NAME.match(name):
		raise GeneratorError(f"event name {name!r}: kebab-case <noun>-<past participle> (hooks/RULES.md E3)")
	bad = [k for k in dataKeys if not DATA_KEY.match(k)]
	if bad:
		raise GeneratorError(f"data keys {bad}: snake_case")
	return registryUpdate(root, "events", "events", name, {"data": dataKeys})


def parser():
	top = argparse.ArgumentParser(description="Create a hook, state kind or event that follows hooks/RULES.md.")
	top.add_argument("--root", default=str(homepath.HOME_ROOT), help="home root to write into (default: this tree)")
	sub = top.add_subparsers(dest="what", required=True)
	hook = sub.add_parser("hook")
	hook.add_argument("name")
	hook.add_argument("--role", required=True, choices=HOOK_ROLES)
	hook.add_argument("--event", required=True)
	hook.add_argument("--matcher")
	hook.add_argument("--policy", required=True, choices=("guard", "record"))
	hook.add_argument("--who", default="all sessions")
	hook.add_argument("--summary", default="what this hook guarantees")
	hook.add_argument("--settings")
	hook.add_argument("--kind", choices=("rule", "flow"), help="rule or flow (hooks/RULES.md H14); required")
	state = sub.add_parser("state")
	state.add_argument("kind")
	state.add_argument("--component", required=True)
	state.add_argument("--format", required=True, choices=("json", "jsonl"))
	state.add_argument("--writer", required=True)
	state.add_argument("--file")
	state.add_argument("--retention", default="until-archive")
	state.add_argument("--strict", action="store_true")
	state.add_argument("--multi-writer", action="store_true", help="more than one writer: lock declared (S9)")
	state.add_argument("--location", choices=("home",), help="home-level state in <home>/state/<component>/ (S1)")
	event = sub.add_parser("event")
	event.add_argument("name")
	event.add_argument("--data", required=True, help="comma-separated data keys")
	return top


def main(argv=None):
	args = parser().parse_args(argv)
	root = Path(args.root).resolve()
	try:
		if args.what == "hook":
			paths, fragment = newHook(
				root, args.name, (args.event, args.matcher), args.policy, args.who, args.summary, args.settings, args.role, args.kind
			)
			print("\n".join(f"wrote {p}" for p in paths))
			print("settings.json fragment (merge into the event's list):")
			print(json.dumps(fragment, indent=1))
		elif args.what == "state":
			print(
				f"registered in {newState(root, args.kind, args.component, args.format, args.writer, args.file, args.retention, args.strict, args.multi_writer, args.location)}"
			)
		else:
			keys = [k.strip() for k in args.data.split(",") if k.strip()]
			print(f"registered in {newEvent(root, args.name, keys)}")
	except GeneratorError as error:
		print(f"new-artifact: {error}", file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main())
