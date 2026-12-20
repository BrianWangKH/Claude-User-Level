#!/usr/bin/env python3
"""Checks that the gate sandbox (home.json gate_sandbox, hooks/lib/qg_common.py sandboxArgv) hides everything the
home settings' Bash sandbox denies reading (a tool, not a hook; the apply tool, not included in the public version, runs it).

Usage: sandbox-hide-check.py [--file PATH]
  Reads sandbox.filesystem.denyRead of the settings file (default settings.json of this home; --file another) and
  the effective gate_sandbox (homeconfig.load: config/local.json included). Each entry resolves by the sandbox
  path prefixes (code.claude.com/docs/en/settings-reference, "Sandbox path prefixes": `/` or `//` absolute, `~/`
  the home directory, `./` or no prefix relative; a trailing `/**` covers the same directory as the path):
  - every path is first resolved by its text ('.' and '..' with os.path.normpath; symlinks are not followed: the
    sandboxing docs describe a denied path's real location only on macOS, "Denied paths that pass through a
    symlink");
  - an absolute or `~/` path is covered when a gate_sandbox `hide` path, $HOME or /tmp (both replaced by an empty
    tmpfs in the gate) is the path or above it, no home_read or home_write path (put back into the gate) is the
    path or above it, and every put-back path below it is re-opened by the settings' allowRead (an allowRead
    entry at or above the put-back path and narrower than the denied one: the narrower rule applies, sandboxing
    docs, "Configure sandboxing"), since the gate would otherwise show what the settings still deny;
  - a path with a `**/` segment: its literal part before the first wildcard is checked as above, and the rest
    after the `**/` names an entry inside any directory, so inside the checkouts the gate binds back as well: a
    `hide_inside` entry must be that rest or above it (`.hook-only` covers `.hook-only/hook-read-only`);
  - a relative entry names a path inside a checkout (the docs resolve it against ~/.claude for user settings,
    which $HOME already hides; checked inside every checkout as well, the stricter reading): a `hide_inside`
    entry must be it or above it;
  - any other wildcard: its literal part before the first wildcard is checked as an absolute path.
  Prints one line per entry the gate doesn't cover, with the reason.
Exit 0 every entry covered, 1 an entry not covered or a file that can't be read, 2 usage. The sandbox can't read
settings.json: run it in the person's terminal.
Fails: closed — a settings file or gate_sandbox section that can't be read is exit 1, never a pass.
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402

WILDCARDS = ("*", "?", "[")
REPLACED = ("/tmp",)  # sandboxArgv mounts a fresh tmpfs here besides $HOME


def isWild(part):
	return any(mark in part for mark in WILDCARDS)


def normal(path):
	"""The path without a trailing `/**` or slash (the docs: both cover the same directory as the path itself)."""
	while path.endswith("/**"):
		path = path[: -len("/**")]
	return path.rstrip("/") or "/"


def under(path, top):
	"""Whether path is top or below it (both absolute and normalised)."""
	return path == top or path.startswith(top.rstrip("/") + "/")


def lexical(path):
	"""path with '.' and '..' resolved by its text (os.path.normpath; symlinks are not followed), or None when a '..'
	follows a wildcard segment (its meaning depends on what the wildcard matched)."""
	parts = path.split("/")
	wild = next((index for index, part in enumerate(parts) if isWild(part)), len(parts))
	if ".." in parts[wild:]:
		return None
	return os.path.normpath(path)


def absolute(entry, home):
	"""The entry as an absolute path ('~/' expanded, '//' made single), None for a relative entry."""
	if entry == "~" or entry.startswith("~/"):
		return home + entry[1:]
	if entry.startswith("/"):
		return "/" + entry.lstrip("/")
	return None


def expand(path, home):
	return os.path.normpath(home + path[1:] if path == "~" or path.startswith("~/") else path)


def literalPrefix(path):
	"""(the path's segments up to the first wildcard one, the segments from it on)."""
	parts = path.split("/")
	for index, part in enumerate(parts):
		if isWild(part):
			return "/".join(parts[:index]) or "/", parts[index:]
	return path, []


def hiddenAbove(path, gate, home, allowRead, whole):
	"""Why an absolute path is not hidden in the gate, None when it is. whole: the denied region is the path's whole
	subtree (no wildcard after it), so a put-back path below it re-exposes part of it unless the settings' allowRead
	re-opens that part too (a narrower allowRead inside a denyRead region applies: code.claude.com/docs/en/sandboxing,
	"Configure sandboxing": "When read rules overlap, the rule with the narrower path applies")."""
	hidden = [normal(expand(p, home)) for p in gate.get("hide") or []] + [normal(home), *REPLACED]
	putBack = [normal(expand(p, home)) for p in [*(gate.get("home_read") or []), *(gate.get("home_write") or [])]]
	if not any(under(path, top) for top in hidden):
		return "no gate_sandbox 'hide' path (or $HOME, /tmp) is it or above it"
	back = next((p for p in putBack if under(path, p)), None)
	if back:
		return f"gate_sandbox puts {back} back (home_read or home_write)"
	for back in putBack if whole else []:
		if under(back, path) and not any(under(back, a) and under(a, path) and a != path for a in allowRead):
			return f"gate_sandbox puts {back} back below it, and no settings allowRead re-opens {back}"
	return None


def hiddenInside(rest, gate):
	"""Why a path inside a checkout (relative, its segments) is not hidden there, None when a hide_inside entry is
	it or above it. A wildcard segment ends the literal part; one at the start can't be mapped to an entry."""
	parts = [part for part in rest.split("/") if part not in ("", ".")]
	while parts and parts[0] == "**":
		parts = parts[1:]
	literal = []
	for part in parts:
		if isWild(part):
			break
		literal.append(part)
	if not literal:
		return f"{rest} starts with a wildcard: no gate_sandbox 'hide_inside' entry can cover it"
	entries = [[part for part in normal(e).split("/") if part] for e in gate.get("hide_inside") or []]
	if any(entry and literal[: len(entry)] == entry for entry in entries):
		return None
	return f"no gate_sandbox 'hide_inside' entry is {'/'.join(literal)} or above it"


def problemOf(entry, gate, home, allowRead=()):
	"""Why the gate doesn't hide one denyRead entry, None when it does (module doc). allowRead: the settings'
	allowRead entries as absolute paths (allowReadPaths)."""
	path = absolute(normal(entry), home)
	if path is None:
		inside = lexical(normal(entry))
		if inside is None or inside == ".." or inside.startswith("../"):
			return f"{entry} leaves the checkout or puts '..' after a wildcard: no 'hide_inside' entry can cover it"
		return hiddenInside(inside, gate)
	path = lexical(path)
	if path is None:
		return "a '..' after a wildcard can't be resolved: no gate_sandbox path can be shown to cover it"
	prefix, wild = literalPrefix(path)
	why = hiddenAbove(prefix, gate, home, allowRead, whole=not wild)
	if why or not wild:
		return why
	if wild[0] == "**":
		return hiddenInside("/".join(wild[1:]), gate)
	return None


def allowReadPaths(filesystem, home):
	"""The settings' allowRead entries as absolute paths; a relative one resolves against ~/.claude (user settings,
	"Sandbox path prefixes"); one with a wildcard or an unresolvable '..' re-opens nothing here (stricter)."""
	found = []
	for entry in filesystem.get("allowRead") or []:
		entry = normal(str(entry))
		path = absolute(entry, home) or os.path.join(home, ".claude", entry[2:] if entry.startswith("./") else entry)
		path = lexical(path)
		if path is not None and not any(isWild(part) for part in path.split("/")):
			found.append(path)
	return found


def problems(settings, gate, home):
	"""[(entry, why)] of every denyRead entry the gate doesn't hide."""
	filesystem = (settings.get("sandbox") or {}).get("filesystem") or {}
	entries = filesystem.get("denyRead") or []
	allowRead = allowReadPaths(filesystem, home)
	found = []
	for entry in entries:
		why = problemOf(str(entry), gate, home, allowRead)
		if why:
			found.append((entry, why))
	return found


def main(argv=None):
	parser = argparse.ArgumentParser(description="Check the gate sandbox hides the settings' sandbox denyRead.")
	parser.add_argument("--file", default=os.path.join(homepath.HOME_ROOT, "settings.json"))
	args = parser.parse_args(argv)
	try:
		with open(args.file, encoding="utf-8") as f:
			settings = json.load(f)
		gate = homeconfig.load("gate_sandbox")
		# the sandbox also mounts the wheels (config/wheels.py mounted); as configured, so ~ is the home checked here
		gate["home_read"] = [*(gate.get("home_read") or []), homeconfig.load("driver")["driver_wheels"]]
	except (OSError, ValueError, homeconfig.ConfigError) as error:
		print(f"sandbox-hide-check: can't read the settings ({error})", file=sys.stderr)
		return 1
	found = problems(settings, gate, os.path.normpath(os.path.expanduser("~")))
	for entry, why in found:
		print(f"sandbox-hide-check: denyRead {entry!r} is readable in the gate: {why}")
	return 1 if found else 0


if __name__ == "__main__":
	sys.exit(main())
