#!/usr/bin/env python3
"""The hook suite's launcher: the worker count is granted by the machine-wide suite ledger and held while the suite
runs, so suites started at the same time (other worktrees, a gate) share the memory instead of each counting all of
it (hooks/lib/suite_ledger.py).

Usage: run-suite.py [--shape tree|overlay|core] [--root <dir>] [--profile plain|strict|load] [--collect-ids <file>] [<test path>...] [<pytest option>...]
  run-suite.py --compare-ids <before> <after>
  (from the tree's root, the directory holding hooks/;
  default hooks/tests, not included in the public version; the launcher's own options (--shape, --root, --profile,
  --collect-ids, --compare-ids) come first, then the paths, then the pytest options: from the first argument after the
  launcher's options that starts with -, everything goes to pytest as given, values included: -k <expr>, --tb=short.
  The launcher cannot tell where a pytest option's value ends, so a launcher option after the first pytest option is
  never read as its own; handing it to pytest would hide the mistake, so it is a usage error naming the option)
  --shape tree (default): the suite from the tree. overlay: the tests not marked core_repo, run
  from a copy of the tree named .claude without settings.json and the home.json hooks suite_shape_exclude names
  (the shape the tree has when it is applied to a home), the copy removed when the run ends. core: only the core_repo
  tests, from the tree (hooks/RULES.md T7).
  --root <dir> (tree shape only; a usage error with overlay or core, which run from their own tree): run from <dir>
  instead of the current directory, the test paths as given, relative to it (for example --root . other/tests).
  Grants the workers (suite_command.reservation: at most the CPUs, at least 1, waiting while not even one fits,
  up to suite_ledger_wait_max_seconds), then runs suite_command.suiteArgv's command (the limits, the configured uv
  with suite_uv_args, -n <workers>, --max-worker-restart 0) on every path given, with --suite-held so the suite's
  conftest doesn't hold the same workers again, in this tree's environment without FLOW_INTEGRATION
  (suite_command.suiteEnv). The suite inherits the reservation's locked file: the reservation lasts as long as the
  suite runs, even when this launcher is killed first; it is released when the suite ends, however it ends. A
  SIGTERM, SIGINT or SIGHUP to this launcher is passed to the suite's whole process group, then the suite is waited for, and
  killed (SIGKILL) if it still runs suite_stop_grace_seconds later.
  Temporary files (hooks/lib/suite_tmp.py, home.json hooks suite_tmp): "disk" leaves TMPDIR as it is; "memory"
  gives the suite a new directory in memory as TMPDIR, whose lock the suite inherits too, has the ledger hold its
  limit besides the workers, stops the suite (as a SIGTERM would) once the directory passes the limit or can't be
  measured, and removes it when the suite ends, however it ends.
  Without --profile the profile is home.json hooks.suite_default_profile (a value that is not a profile, or none, refuses
  the run: exit 1, nothing run). --profile plain: the environment is suite_command.suiteEnv's; no HOME check, no `uv cache dir`.
  --profile strict: the suite's process environment is the strictest the launcher offers: the
  gate's allowlist (home.json gate_sandbox env_pass and env_set) plus the variables the env registry gives source
  test (the suite's own inputs: the caller's values), UV_CACHE_DIR as `uv cache dir` prints it, and HOME a new empty
  directory removed when the run ends, however it ends, or the caller's own when HOME_SUITE_KEEP_HOME is set and the
  checks of suite_command.keptHome pass (HOME/.claude is this tree; neither HOME nor this tree is the account's own);
  then nothing is made or removed, and when a check fails nothing runs: exit 1, "run-suite: HOME_SUITE_KEEP_HOME is
  set but <the condition>: nothing run", no empty HOME in its place. The command is the same. TMPDIR is
  the caller's own (memory temporary files: the run directory), not the gate's env_set TMPDIR (the gate's own /tmp).
  `uv cache dir` failing: nothing runs, exit 1.
  --profile load: the strict profile plus a busy host, so the suite runs at a loaded machine's speed: K CPU spinners,
  each in its own process group, K = home.json hooks suite_load_burners_factor x the CPUs this process may use,
  rounded up (suite_command.burners). They run while the suite does and are killed when the run ends, however it
  ends; a burner also ends by itself when this launcher is gone. A factor that is not a positive number: nothing
  runs, exit 1. It is a model of a busy host on this machine, not of a particular machine's load.
  --collect-ids <file>: writes the sorted, unique node IDs of the tests the shape, --root and paths select, one per
  line and nothing else, to <file> (made absolute first: a shape runs from another directory). The launcher builds the
  command itself (the suite's command with -n 0, --collect-only and the shape's selection) and takes no pytest option:
  the verbosity is the base -q of suite_uv_args (exactly one is required) plus whatever a caller adds, and one more
  -q gives per-file counts instead of IDs. No workers are granted and no temporary directory is made. The file is
  replaced in one step, only when pytest exits 0, found IDs and listed as many as its "N tests collected" line says
  (also "N/M tests collected (K deselected)"); otherwise nothing is written, an old file stays, exit 1.
  --compare-ids <before> <after>: stdout "- <id>" for each ID only in <before>, "+ <id>" for each only in <after> (each
  group sorted), "N removed, M added" on stderr; exit 0 when the sets are equal, 1 when they differ or a file can't be
  read, 2 usage. Needs no settings. Hook suites only.
Exit: the suite's exit code (128 + the signal's number when a signal ended it); 1 when the settings (any problem in
local.json included), the memory directory or the ledger can't be used (nothing runs: the grant fails closed,
never a guessed count, and memory never falls back to disk); 1 also when the memory directory's watch gave a reason
to stop, even one found after the suite had ended; 2 usage, a launcher option written after a path or a pytest option included.
Fails: closed — no grant, no run.
"""

import argparse
import contextlib
import os
import pathlib
import pwd
import re
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import suite_command  # noqa: E402
import suite_tmp  # noqa: E402

NAME = "run-suite"
HELD = "--suite-held"  # the test configuration's HELD_OPTION (hooks/tests/conftest.py, not included in the public version)
DEFAULT_TESTS = "hooks/tests"  # not included in the public version
DRIVER_TESTS = "driver/tests"  # the driver's tests: run with the hook tests by default (its pins are in suite_uv_args)
DEFAULT_PATHS = [DEFAULT_TESTS, DRIVER_TESTS]
SHAPES = ("tree", "overlay", "core")
CORE = "core_repo"  # the marker the test configuration registers (hooks/tests/conftest.py, not included in the public version)
TREE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))  # the directory holding hooks/
PROFILES = ("plain", "strict", "load")
KEEP_HOME = "HOME_SUITE_KEEP_HOME"  # suite_command.KEEP_HOME, spelled out here so the inventory sees the loader read it
PARSER = argparse.ArgumentParser(description="Run the hook suite with workers granted by the suite ledger.")
PARSER.add_argument("--shape", choices=SHAPES, default="tree", help="the suite's shape (default: %(default)s)")
PARSER.add_argument("--profile", choices=PROFILES, help="the suite's process environment (default: hooks.suite_default_profile)")
PARSER.add_argument("--root", help="tree shape only: the directory to run from (default: the current one)")
PARSER.add_argument("--collect-ids", metavar="FILE", help="write the sorted unique test IDs to FILE; no pytest option")
PARSER.add_argument("--compare-ids", nargs=2, metavar=("BEFORE", "AFTER"), help="print the IDs only one of two files holds")
PARSER.add_argument("tests", nargs="*", default=DEFAULT_PATHS, help="test paths (default: %(default)s)")
LEADING = {  # the launcher's own options (the parser's, the one source): the number of values each takes
	option: action.nargs or 1 for action in PARSER._actions if not isinstance(action, argparse._HelpAction) for option in action.option_strings
}
COLLECTED = re.compile(r"(\d+)(?:/\d+)? tests? collected\b")  # the summary: "N tests collected", "N/M ... (K deselected)"


def suiteArgv(values, uv, tests, workers, options=(), select=()):
	"""The command: suite_command.suiteArgv's for the tests (its tests argument holds the first; the rest follow it)
	plus the selection (select: pytest arguments, e.g. -m <expr>), --suite-held and the pytest options given (e.g.
	-k <expr>)."""
	argv = suite_command.suiteArgv(values, uv, tests[0], workers, NAME)
	at = argv.index(tests[0]) + 1
	return argv[:at] + list(tests[1:]) + argv[at:] + [*select, HELD, *options]


def suiteArgs(space, granted, env=None):
	"""suite_command.runSuite's arguments besides the command: the environment (env: the profile's; none: suiteEnv's)
	and the descriptors the suite inherits; in memory mode (space) also its TMPDIR (it wins over the environment's: the
	run directory, never a shared one), the run directory's lock and the watcher, started here."""
	env = suite_command.suiteEnv() if env is None else env
	if space is None:
		return {"env": env, "pass_fds": (granted.fd,)}
	space.watch()
	return {"env": {**env, "TMPDIR": space.path}, "pass_fds": (granted.fd, space.lockFd), "stopReason": space.stopReason}


@contextlib.contextmanager
def shaped(shape, values, root=None):
	"""(the pytest selection, the extra runSuite arguments) of the shape; in overlay the copy exists while the block
	runs and is removed after it, however it ends. root: the directory the tree shape runs from (none: as launched)."""
	if shape == "tree":
		yield [], {} if root is None else {"cwd": root}
	elif shape == "core":
		yield ["-m", CORE], {"cwd": TREE}
	else:
		parent = tempfile.mkdtemp(prefix="run-suite-overlay-")
		try:
			copy = suite_command.overlayTree(TREE, os.path.join(parent, ".claude"), values["suite_shape_exclude"])
			yield ["-m", f"not {CORE}"], {"cwd": copy}
		finally:
			shutil.rmtree(parent, ignore_errors=True)


@contextlib.contextmanager
def profiled(profile, cache, burners=0, kept=None):
	"""The environment the profile gives the suite (plain: None, suiteEnv's). strict: the gate's allowlist and the registry's test
	variables, over this process's with UV_CACHE_DIR = cache, TMPDIR the caller's own (memory mode: suiteArgs replaces it
	with the run directory), HOME kept (the caller's own, accepted by suite_command.keptHome: nothing made, nothing
	removed) or, when none is kept, a new empty directory that exists while the block runs and is removed after it.
	load: the strict one, and burners CPU spinners (suite_command.burners) that run while the block does."""
	if profile == "plain":
		yield None
		return
	home = kept or tempfile.mkdtemp(prefix="run-suite-home-")
	try:
		environ = {**os.environ, "UV_CACHE_DIR": cache}
		strict = suite_command.strictEnv(environ, homeconfig.load("gate_sandbox"), home, homeconfig.load("env"))
		# A cold session cache needs the installed wheels. Never forward arbitrary package sources.
		wheels = pathlib.Path(homeconfig.load("driver")["driver_wheels"]).expanduser()
		if os.environ.get("UV_FIND_LINKS") == wheels.as_uri() and wheels.is_dir():
			strict["UV_FIND_LINKS"] = wheels.as_uri()
		# the gate's env_set TMPDIR=/tmp names the fresh /tmp inside the gate's bwrap, never a session's shared /tmp
		with suite_command.burners(burners if profile == "load" else 0):
			yield {**strict, "TMPDIR": tempfile.gettempdir()}  # the caller's TMPDIR, as tempfile resolves it
	finally:
		if kept is None:
			shutil.rmtree(home, ignore_errors=True)


def burnerCount(args, values):
	"""How many burners the run starts: the load profile's (suite_command.burnerCount of home.json hooks
	suite_load_burners_factor and the CPUs this process may use), 0 for every other profile (the key is not read)."""
	if args.profile != "load":
		return 0
	return suite_command.burnerCount(values["suite_load_burners_factor"], len(os.sched_getaffinity(0)))


def runShaped(args, values, uv, granted, options, space, cache=None, burners=0, kept=None):
	"""The suite's exit code, run in the shape args.shape names (shaped) and the environment of args.profile (profiled,
	with the HOME kept: the caller's own, or none)."""
	with shaped(args.shape, values, args.root) as (select, where), profiled(args.profile, cache, burners, kept) as env:
		argv = suiteArgv(values, uv, args.tests, granted.workers, options, select)
		return suite_command.runSuite(argv, **suiteArgs(space, granted, env), **where)


def accountHome():
	"""The account database's home directory of this process's uid (KeyError when the uid has no entry)."""
	return pwd.getpwuid(os.getuid()).pw_dir


def callerVariables():
	"""This process's environment with HOME_SUITE_KEEP_HOME as the settings loader reads it (homeconfig.env: the registry
	says what it is; ConfigError when the registry doesn't hold it), for suite_command.keptHome."""
	variables = dict(os.environ)
	variables[KEEP_HOME] = homeconfig.env(KEEP_HOME) or ""
	return variables


def defaultProfile(values, given):
	"""The profile of a suite run: the one given, else hooks.suite_default_profile; ValueError naming the key when the
	setting is missing or is not a profile (never a silent fallback)."""
	if given is not None:
		return given
	value = values.get("suite_default_profile")
	if value not in PROFILES:
		raise ValueError(f"suite_default_profile must be one of {', '.join(PROFILES)}, got {value!r}")
	return value


def refusedHome(error):
	sys.stderr.write(f"{NAME}: {suite_command.KEEP_HOME} is set but {error}: nothing run\n")
	return 1


def refused(error):
	sys.stderr.write(f"{NAME}: no workers granted, nothing run: {error}\n")
	return 1


def keptFor(profile):
	"""(the HOME the run keeps or None, None) or (None, the exit code of the refusal). plain reads nothing of the caller's HOME."""
	if profile == "plain":
		return None, None
	try:
		return suite_command.keptHome(callerVariables(), TREE, accountHome), None
	except ValueError as error:
		return None, refusedHome(error)
	except homeconfig.ConfigError as error:  # the registry can't say what the variable is: not a refusal of a HOME
		return None, refused(error)


def misplacedOptions(tail):
	"""The launcher options written in the tail (from the first pytest option on, up to a `--`), as written without any
	=value, each once, in order."""
	found = []
	for token in tail:
		if token == "--":
			break
		name = token.split("=", 1)[0]
		if name in LEADING and name not in found:
			found.append(name)
	return found


def refuseMisplaced(tail):
	"""A usage error (exit 2) naming the launcher options written in the pytest tail; nothing when there are none."""
	misplaced = misplacedOptions(tail)
	if misplaced:
		PARSER.error(f"{', '.join(misplaced)} is a launcher option, not a pytest option: give it, with its value as a separate argument, "
			"before the test paths and the pytest options (usage: run-suite.py [launcher options] [test paths] [pytest options]); "
			"a pytest value spelled like a launcher option is attached to its short option (-k--root)")


def parseArgs(argv):
	"""(the launcher's own arguments, the pytest options): only the leading options of LEADING (--shape, --profile,
	--root, --collect-ids, --compare-ids, each with its values) are the launcher's; from the first other option on, all
	goes to pytest as given (so -k foo keeps its value). A launcher option in that tail is a usage error."""
	parser = PARSER
	lead = 0
	while argv[lead:lead + 1] and argv[lead] in LEADING:
		lead += 1 + LEADING[argv[lead]]
	at = next((i for i, a in enumerate(argv) if i >= lead and a.startswith("-")), len(argv))
	args = parser.parse_args(argv[:at])
	args.tests = list(args.tests)  # never the parser's shared default list
	refuseMisplaced(argv[at:])
	if args.root is not None and args.shape != "tree":
		parser.error("--root goes with the tree shape only: overlay and core run from their own tree")
	if args.profile is not None and (args.collect_ids is not None or args.compare_ids is not None):
		parser.error("--profile goes with a suite run only: the ID listings run no tests of their own environment")
	if args.collect_ids is not None and args.compare_ids is not None:
		parser.error("--collect-ids and --compare-ids are two modes: give one")
	if (args.collect_ids is not None or args.compare_ids is not None) and argv[at:]:
		parser.error("--collect-ids and --compare-ids take no pytest option: the launcher builds the listing command itself")
	if args.compare_ids is not None and (args.shape != "tree" or args.root is not None or args.tests != DEFAULT_PATHS):
		parser.error("--compare-ids reads two files: no shape, root or test path")
	if args.collect_ids is not None:
		args.collect_ids = os.path.abspath(args.collect_ids)  # before any shape changes the directory
	return args, argv[at:]


def readIds(path):
	with open(path, encoding="utf-8") as handle:
		return {line.strip() for line in handle if line.strip()}


def compareIds(before, after):
	"""Exit code of --compare-ids (module doc): the IDs in only one of the two files, as sets."""
	try:
		old, new = readIds(before), readIds(after)
	except (OSError, ValueError) as error:
		sys.stderr.write(f"{NAME}: can't read the ID files: {error}\n")
		return 1
	removed, added = sorted(old - new), sorted(new - old)
	sys.stdout.write("".join([*(f"- {i}\n" for i in removed), *(f"+ {i}\n" for i in added)]))
	sys.stderr.write(f"{NAME}: {len(removed)} removed, {len(added)} added\n")
	return 1 if removed or added else 0


def checkedIds(code, text):
	"""The sorted unique IDs of a collect-only listing; ValueError naming why it can't be trusted: pytest's exit code not
	0 (5: nothing collected), no ID line (a line holding ::), or a count different from the summary's N."""
	if code != 0:
		raise ValueError(f"pytest exited {code}" + (" (nothing collected: check the shape and the paths)" if code == 5 else ""))
	lines = text.splitlines()
	ids = [line.strip() for line in lines if "::" in line]
	counts = [int(found.group(1)) for found in map(COLLECTED.match, lines) if found]
	if not ids:
		raise ValueError("the listing holds no test ID")
	if counts != [len(ids)]:
		raise ValueError(f"{len(ids)} ID lines but the summary line(s) say {counts or 'nothing'}: the listing format changed")
	return sorted(set(ids))


def writeIds(target, ids):
	"""ids, one per line, put at target in one step: written to a temporary file beside it, then os.replace."""
	handle, staged = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".collect-ids-")
	try:
		with os.fdopen(handle, "w", encoding="utf-8") as out:
			out.write("".join(f"{i}\n" for i in ids))
		os.replace(staged, target)
	finally:
		with contextlib.suppress(OSError):
			os.unlink(staged)  # still there only when the replace did not happen


def listIds(args, values, uv, out):
	"""pytest's exit code for the collect-only run of the shape, its stdout into out (a file: a pipe would fill)."""
	with shaped(args.shape, values, args.root) as (select, where):
		argv = suiteArgv(values, uv, args.tests, 0, ["--collect-only"], select)
		return suite_command.runSuite(argv, env=suite_command.suiteEnv(), stdout=out, **where)


def collectIds(args):
	"""Exit code of --collect-ids (module doc)."""
	raw = None
	try:
		values, uv = suite_command.configured(NAME)
		quiet = suite_command.uvArgs(values).count("-q")
		if quiet != 1:
			raise ValueError(f"suite_uv_args holds {quiet} -q, the one-ID-per-line listing needs exactly 1")
		handle, raw = tempfile.mkstemp(dir=os.path.dirname(args.collect_ids), prefix=".collect-raw-")
		sys.stderr.write(f"{NAME}: collecting test IDs, no workers\n")
		with os.fdopen(handle, "w", encoding="utf-8") as out:
			code = listIds(args, values, uv, out)
		with open(raw, encoding="utf-8") as listing:
			text = listing.read()
		ids = checkedIds(code, text)
		writeIds(args.collect_ids, ids)
	except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
		sys.stderr.write(f"{NAME}: no ID file written: {error}\n")
		return 1
	finally:
		if raw is not None:
			with contextlib.suppress(OSError):
				os.unlink(raw)
	sys.stderr.write(f"{NAME}: {len(ids)} test IDs written to {args.collect_ids}\n")
	return 0


def main(argv):
	args, options = parseArgs(argv)
	if args.compare_ids is not None:
		return compareIds(*args.compare_ids)
	if args.collect_ids is not None:
		return collectIds(args)
	try:  # the settings first: the profile comes from them; nothing is made or granted yet
		choice = suite_tmp.choose(NAME)
		values, uv = suite_command.configured(NAME)
		args.profile = defaultProfile(values, args.profile)
	except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
		return refused(error)
	kept, refusal = keptFor(args.profile)  # before anything is made or granted: the caller's HOME is accepted or the run is refused
	if refusal is not None:
		return refusal
	try:
		cache = None if args.profile == "plain" else suite_command.uvCacheDir(uv)  # before anything is made: fails closed
		burners = burnerCount(args, values)  # likewise
		space = suite_tmp.prepare(choice, NAME)  # None on disk
	except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
		return refused(error)
	try:
		try:
			grant = suite_command.reservation(**({} if space is None else {"extraKb": space.extraKb}))
			granted = grant.__enter__()
		except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
			return refused(error)
		try:
			sys.stderr.write(f"{NAME}: {granted.workers} worker(s) granted by the suite ledger\n")
			# the suite inherits the reservation's lock: killed, this launcher can't drop the reservation while it runs
			# a SIGTERM, SIGINT or SIGHUP to this launcher stops the suite too (suite_command.runSuite)
			code = runShaped(args, values, uv, granted, options, space, cache, burners, kept)
		finally:
			try:
				stopped = None if space is None else space.close()  # while the ledger still holds its memory
			finally:
				grant.__exit__(None, None, None)
	finally:
		if space is not None:
			space.close()  # when no grant was made; else nothing
	if stopped is not None:
		return 1
	return code if code >= 0 else 128 - code  # ended by a signal: the shell's 128 + its number


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
