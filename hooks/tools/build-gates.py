#!/usr/bin/env python3
"""Builds the Rust binaries and installs each one into its directory (a tool, not a hook).

Two lists of home.json toolchains, each entry (name, manifest, binary): gate_binaries are the gates, installed as
gate_bin_dir/<binary>; session_binaries are the programs a session runs itself (scripts/related-tests), installed as
session_bin_dir/<binary> (the agents' sandbox can read scripts/ but not hooks/). For each entry: cargo (toolchains
tools.cargo) builds the manifest in release mode, offline and locked, with CARGO_HOME = cargo_home and CARGO_TARGET_DIR =
gate_build_dir (one directory for all of them, so no crate writes target/ into the checkout). The built release binary is
copied to a temporary file in the install directory, made executable (0755) and renamed over the binary (os.replace):
a reader sees the old binary or the whole new one, never half of one. An entry that fails keeps the binary it had.

Usage: build-gates.py [--bin-dir PATH] [--session-bin-dir PATH] [--build-dir PATH] [name ...]
  No name: every entry of gate_binaries, then of session_binaries, in config order. Names: only those (a name no entry
  has is a usage error; a name both lists share is a configuration error).
  --bin-dir / --session-bin-dir / --build-dir: the install and cargo target directories instead of gate_bin_dir /
  session_bin_dir / gate_build_dir (relative paths are taken from the home root; the tests use them so no real binary is written).
  Prints one line per entry: "built <name>: <installed path>" or "failed <name>: <first error line>". Every entry is
  tried, even after a failure.
Exit 0 every named entry built and installed, 1 a build failed or the settings can't be used, 2 usage error.
Fails: open per entry — a failed entry is reported and the binary it had stays; a configuration error stops before any build.
"""

import argparse
import collections
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import tool_paths  # noqa: E402

SECTION = "toolchains"
GATES = "gate_binaries"
SESSION = "session_binaries"
Gate = collections.namedtuple("Gate", "name manifest binary")
GATE_KEYS = ("name", "manifest", "binary")


def setting(section, key, kind):
	"""A non-empty value of the given type from the toolchains section, ConfigError otherwise."""
	value = section.get(key)
	if isinstance(value, bool) or not isinstance(value, kind) or not value:
		raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {key} must be a non-empty {kind.__name__}")
	return value


def gateList(section, key=GATES):
	"""The entries of the list `key` as Gate tuples: gate_binaries must not be empty, session_binaries may be. ConfigError
	for an entry that is not name, manifest and binary strings, a binary with a / in it, or a name or binary that two
	entries share."""
	entries = section.get(key)
	if not isinstance(entries, list) or (not entries and key == GATES):
		raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {key} must be a list"
			+ (" that is not empty" if key == GATES else ""))
	gates = []
	for entry in entries:
		if not isinstance(entry, dict) or sorted(entry) != sorted(GATE_KEYS):
			raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {key} entry {entry!r} needs exactly "
				"name, manifest and binary")
		if any(not isinstance(entry[field], str) or not entry[field] for field in GATE_KEYS) or "/" in entry["binary"]:
			raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {key} entry {entry!r}: name, manifest "
				"and binary must be non-empty strings, and binary a file name")
		gates.append(Gate(**entry))
	for field in ("name", "binary"):
		values = [getattr(gate, field) for gate in gates]
		if len(set(values)) != len(values):
			raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {key} has a repeated {field}")
	return gates


def selectGates(gates, names):
	"""The gates named, in config order; every gate for no name. ValueError for a name no gate has."""
	if not names:
		return list(gates)
	known = [gate.name for gate in gates]
	unknown = [name for name in names if name not in known]
	if unknown:
		raise ValueError(f"unknown gate {', '.join(unknown)} (known: {', '.join(known)})")
	return [gate for gate in gates if gate.name in names]


def homePath(rel):
	"""rel as a path: relative values are taken from the home root, absolute ones as they are."""
	return os.path.join(homepath.HOME_ROOT, os.path.expanduser(rel))


def buildArgv(cargo, manifest):
	"""The cargo command that builds one gate's release binary offline, from the lock file only."""
	return [cargo, "build", "--release", "--offline", "--locked", "--manifest-path", manifest]


def buildEnv(cargoHome, buildDir, base=None):
	"""The environment of a build: the given one (default this process's) with CARGO_HOME and CARGO_TARGET_DIR set."""
	env = dict(os.environ if base is None else base)
	env["CARGO_HOME"] = cargoHome
	env["CARGO_TARGET_DIR"] = buildDir
	return env


def firstErrorLine(stderr, code):
	"""The first line of cargo's stderr that starts with error, else its last line, else a note on the exit code."""
	lines = [line.strip() for line in stderr.splitlines() if line.strip()]
	for line in lines:
		if line.startswith("error"):
			return line
	return lines[-1] if lines else f"cargo exited {code} with no message"


def installAtomic(source, binDir, binary):
	"""Copies source to a temporary file in binDir, makes it 0755 and renames it over binDir/binary. A failure removes
	the temporary file and leaves binDir/binary as it was. Returns the installed path."""
	os.makedirs(binDir, exist_ok=True)
	fd, temp = tempfile.mkstemp(dir=binDir, prefix=f".{binary}.", suffix=".tmp")
	try:
		with os.fdopen(fd, "wb") as out, open(source, "rb") as src:
			shutil.copyfileobj(src, out)
		# nosemgrep: insecure-file-permissions — installed gate binaries need owner write and public read/execute.
		os.chmod(temp, 0o755)
		target = os.path.join(binDir, binary)
		os.replace(temp, target)
	except BaseException:
		if os.path.exists(temp):
			os.remove(temp)
		raise
	return target


def buildGate(gate, cargo, cargoHome, buildDir, binDir, timeout):
	"""(built, line) for one gate: the build, then the install. line is the report line (module doc)."""
	manifest = homePath(gate.manifest)
	if not os.path.isfile(manifest):
		return False, f"failed {gate.name}: no manifest at {manifest}"
	try:
		# nosemgrep: dangerous-subprocess-use-audit — invokes the configured Cargo binary with a constructed argv list, never a shell string.
		done = subprocess.run(buildArgv(cargo, manifest), env=buildEnv(cargoHome, buildDir), capture_output=True,
			text=True, timeout=timeout, check=False, cwd=os.path.dirname(manifest))
	except subprocess.TimeoutExpired:
		return False, f"failed {gate.name}: cargo build timed out after {timeout} s"
	except OSError as error:
		return False, f"failed {gate.name}: cannot run {cargo}: {error}"
	if done.returncode != 0:
		return False, f"failed {gate.name}: {firstErrorLine(done.stderr, done.returncode)}"
	built = os.path.join(buildDir, "release", gate.binary)
	if not os.path.isfile(built):
		return False, f"failed {gate.name}: cargo built no {built}"
	try:
		installed = installAtomic(built, binDir, gate.binary)
	except OSError as error:
		return False, f"failed {gate.name}: cannot install into {binDir}: {error}"
	return True, f"built {gate.name}: {installed}"


def main(argv=None):
	parser = argparse.ArgumentParser(description="Build the Rust binaries (gates and session tools) and install them.")
	parser.add_argument("gates", nargs="*", help="entry names to build (default: every entry of gate_binaries, then of "
		"session_binaries)")
	parser.add_argument("--bin-dir", help="gate install directory instead of gate_bin_dir (relative: from the home root)")
	parser.add_argument("--session-bin-dir", help="session install directory instead of session_bin_dir (relative: from the home root)")
	parser.add_argument("--build-dir", help="cargo target directory instead of gate_build_dir (relative: from the home root)")
	args = parser.parse_args(argv)
	try:
		section = homeconfig.load(SECTION)
		gates, session = gateList(section, GATES), gateList(section, SESSION)
		shared = {gate.name for gate in gates} & {tool.name for tool in session}
		if shared:
			raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: {', '.join(sorted(shared))} is in both {GATES} "
				f"and {SESSION}")
		chosen = selectGates(gates + session, args.gates)
	except ValueError as error:
		parser.error(str(error))
	except homeconfig.ConfigError as error:
		print(f"build-gates: {error}", file=sys.stderr)
		return 1
	try:
		programs = tool_paths.toolPrograms(section)
		if "cargo" not in programs:
			raise homeconfig.ConfigError(f"{homeconfig.where(SECTION)}: tools.cargo is not set")
		cargo = tool_paths.toolPath("cargo", programs["cargo"], homeconfig.where(SECTION))
		cargoHome = os.path.expanduser(setting(section, "cargo_home", str))
		timeout = setting(section, "gate_build_timeout_seconds", int)
		binDir = homePath(args.bin_dir or setting(section, "gate_bin_dir", str))
		sessionDir = homePath(args.session_bin_dir or setting(section, "session_bin_dir", str))
		buildDir = homePath(args.build_dir or setting(section, "gate_build_dir", str))
	except homeconfig.ConfigError as error:
		print(f"build-gates: {error}", file=sys.stderr)
		return 1
	sessionNames = {tool.name for tool in session}
	failed = []
	for entry in chosen:
		installDir = sessionDir if entry.name in sessionNames else binDir
		built, line = buildGate(entry, cargo, cargoHome, buildDir, installDir, timeout)
		print(line)
		if not built:
			failed.append(entry.name)
	return 1 if failed else 0


if __name__ == "__main__":
	sys.exit(main())
