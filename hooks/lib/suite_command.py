"""The command line of a full hook-suite run (hooks/RULES.md T8): bash setting the
limits, then the configured uv with home.json hooks suite_uv_args, the tests directory, `-n <workers>` and
`--max-worker-restart 0` (a worker that dies fails the run instead of being replaced).

The limits (suiteLimits, worked out in Python on the host): the process limit is the account's processes and threads
now (processCount) plus suite_process_headroom_count (relative to what runs, so other sessions aren't starved), the
virtual memory limit is suite_virtual_memory_max_kb; a limit already tighter (a hard limit the process inherited,
which no process may raise) stays as it is. The bash wrapper sets the two numbers and exits 125 when one can't be
set, before the command starts; qg_common.runCommand(limits=) sets the same numbers on a gate's bwrap process.
The settings of a draft's run (configured): home.json hooks and the configured uv (toolchains.tools.uv), checked;
its environment (suiteEnv): this process's without FLOW_INTEGRATION (the default mode).
Readers: hooks/tools/public-check.py (not included in the public version; the clean-install run), hooks/worker/auto-merge.py (the pre-merge suite).
"""

import contextlib
import os
import resource
import shutil
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import suite_ledger  # noqa: E402
import tool_paths  # noqa: E402
from memory_fit import MEMINFO, fitCount  # noqa: E402

# A draft's suite runs with this variable unset (the default mode); no home program reads it.
UNSET = ("FLOW_INTEGRATION",)

# $1 the process limit, $2 the memory limit in KB (both already worked out by suiteLimits), the rest the command.
LIMITED = ('cap() { h=$(ulimit -H "$1"); if [ "$h" = unlimited ] || [ "$2" -lt "$h" ]; then echo "$2"; else echo "$h"; fi; }; '
	'ulimit -u "$(cap -u "$1")" || exit 125; ulimit -v "$(cap -v "$2")" || exit 125; shift 2; exec "$@"')


def processCount(uid=None, procDir="/proc"):
	"""The threads (tasks) of the processes uid owns, as `ps -u <uid> -L` counts them: what RLIMIT_NPROC counts, so
	it must be taken on the host, never inside a pid namespace. A process that vanishes while read is skipped."""
	uid = os.getuid() if uid is None else uid
	total = 0
	for entry in os.listdir(procDir):
		if not entry.isdigit():
			continue
		try:
			with open(os.path.join(procDir, entry, "status"), encoding="utf-8") as f:
				owner = next(int(line.split()[1]) for line in f if line.startswith("Uid:"))
			if owner == uid:
				total += len(os.listdir(os.path.join(procDir, entry, "task")))
		except (OSError, StopIteration, ValueError):
			continue
	return total


def suiteLimits(values, processCount=None, hard=None):
	"""{"nproc": processes, "as_kb": virtual memory in KB} of a full suite run (module doc): the account's
	processCount (default: now, taken here) plus suite_process_headroom_count, and suite_virtual_memory_max_kb; a
	hard = {"nproc", "as"} (bytes) tighter than either stays as it is (no process may raise it). Without hard
	nothing is capped here: what sets the limits (the wrapper, qg_common.limitsPreexec) caps by the hard limit it
	has itself."""
	# the parameter hides the function of the same name, hence globals()
	count = globals()["processCount"]() if processCount is None else processCount
	hard = {"nproc": resource.RLIM_INFINITY, "as": resource.RLIM_INFINITY} if hard is None else hard
	nproc = count + values["suite_process_headroom_count"]
	asKb = values["suite_virtual_memory_max_kb"]
	if hard["nproc"] != resource.RLIM_INFINITY:
		nproc = min(nproc, hard["nproc"])
	if hard["as"] != resource.RLIM_INFINITY:
		asKb = min(asKb, hard["as"] // 1024)
	return {"nproc": nproc, "as_kb": asKb}


def suiteWorkers(meminfo=MEMINFO):
	"""The pytest-xdist worker count (-n) of the hook suite (suite-workers.py prints it): what the machine-wide
	ledger would grant now (suite_ledger.peek: the memory share of MemTotal less what the suites running now have
	reserved, and of MemAvailable; suite_cpu_share_factor of the CPUs their workers leave free), at least 1, at most
	the CPUs this process may use. Not held: the suite that runs
	with it reserves it itself (the test configuration, not included in the public version). ValueError, OSError or a settings error when it can't be
	worked out, never a guessed count."""
	return suite_ledger.peek(len(os.sched_getaffinity(0)), meminfo)


FORWARDED = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)  # a stop, Ctrl-C, the terminal closing


POLL_SECONDS = 0.5  # how often a stopping suite is checked against its grace time


def killGroup(pid, sig):
	try:
		os.killpg(pid, sig)
	except ProcessLookupError:
		pass


def graceOf(graceSeconds=None):
	"""suite_stop_grace_seconds (or graceSeconds), checked: ValueError unless a positive number."""
	grace = homeconfig.load("hooks")["suite_stop_grace_seconds"] if graceSeconds is None else graceSeconds
	if isinstance(grace, bool) or not isinstance(grace, (int, float)) or grace <= 0:
		raise ValueError(f"suite_stop_grace_seconds must be a positive number, got {grace!r}")
	return grace


def runSuite(argv, graceSeconds=None, clock=time.monotonic, stopReason=None, **popenArgs):
	"""The suite's exit code (negative: the signal that ended it). It starts in its own process group; a SIGTERM,
	SIGINT or SIGHUP this process gets while it runs is passed to that whole group (pytest and its workers), and a
	group still running suite_stop_grace_seconds (graceSeconds) later is killed (SIGKILL): a launcher that is stopped
	stops its suite, a suite that ignores the signal can't hold it forever, and whatever the launcher holds (its
	ledger reservation) lasts until the suite has ended. The handlers are in place before the suite starts: a signal
	that comes first is passed on as soon as it has. stopReason (a function returning why the suite must stop, or
	None) is asked at every poll; once it gives a reason, the suite is stopped as by a SIGTERM to this process (the
	same signal to the group, the same grace time). Main thread only (signal handlers)."""
	grace = graceOf(graceSeconds)
	started, stopping = [], []

	def forward(signum, _frame):
		if not stopping:
			stopping.append((clock(), signum))
		if started:
			killGroup(started[0].pid, signum)

	previous = {sig: signal.signal(sig, forward) for sig in FORWARDED}
	try:
		proc = subprocess.Popen(argv, start_new_session=True, **popenArgs)
		started.append(proc)
		if stopping:  # stopped before the suite existed
			killGroup(proc.pid, stopping[0][1])
		while True:
			try:
				return proc.wait(timeout=POLL_SECONDS)
			except subprocess.TimeoutExpired:
				if not stopping and stopReason is not None and stopReason() is not None:
					forward(signal.SIGTERM, None)
				if stopping and clock() - stopping[0][0] >= grace:
					killGroup(proc.pid, signal.SIGKILL)
	finally:
		for sig, handler in previous.items():
			signal.signal(sig, handler)


@contextlib.contextmanager
def reservation(meminfo=MEMINFO, waitMaxSeconds=None, cancel=None, extraKb=0, cpus=None):
	"""The suite_ledger.Reservation the machine-wide ledger grants (wanted: the CPUs this process may use; granted: what
	memory allows and its share of the free CPUs), held while
	the block runs; a grant made although not even one worker fit is said on stderr. Raises as suiteWorkers does
	(fails closed: never a guessed count); cancel: suite_ledger.reserve's (Cancelled once it is set); extraKb:
	suite_ledger.reserve's (memory held besides the workers'; NoRoom, a ValueError); cpus: suite_ledger.reserve's (the
	CPU count the free CPUs are worked out from: the cap of a cgroup containment; None: the CPUs this process may use)."""
	with suite_ledger.reserve(len(os.sched_getaffinity(0)), meminfo, waitMaxSeconds=waitMaxSeconds, extraKb=extraKb,
			cpus=cpus, **suite_ledger.cancelKwargs(cancel)) as granted:
		if granted.waited:
			sys.stderr.write("suite_command: not even one worker fit next to the suites running now; started with 1 "
				"anyway\n")
		yield granted


@contextlib.contextmanager
def reservedWorkers(meminfo=MEMINFO, waitMaxSeconds=None, cancel=None, cpus=None):
	"""The worker count the machine-wide ledger grants (suite_ledger.reserve, at most the CPUs this process may use),
	held while the block runs: for a suite started here (hooks/tools/run-suite.py; auto-merge's sandboxed `suite`,
	whose own process can't reach the ledger). waitMaxSeconds as suite_ledger.reserve. Raises as suiteWorkers does
	(fails closed: never a guessed count); cancel and cpus as reservation."""
	with reservation(meminfo, waitMaxSeconds, cpus=cpus, **suite_ledger.cancelKwargs(cancel)) as granted:
		yield granted.workers


def workerCount(availableKb, shareFactor, workerMemoryKb, cpus):
	"""Workers that fit in shareFactor of availableKb at workerMemoryKb each: at least 1, at most cpus."""
	return fitCount(availableKb, shareFactor, workerMemoryKb, cpus, "suite_memory_share_factor",
		"suite_worker_memory_kb")


def uvArgs(values):
	"""home.json hooks suite_uv_args, checked: ValueError unless a non-empty list of strings."""
	args = values["suite_uv_args"]
	if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
		raise ValueError("suite_uv_args: a non-empty list of strings")
	return args


def limited(values, name, argv):
	"""argv run inside the limits (module doc); name is the wrapper's $0 (who runs it, for ps)."""
	limits = suiteLimits(values)
	return ["bash", "-c", LIMITED, name, str(limits["nproc"]), str(limits["as_kb"]), *argv]


def configured(name):
	"""(home.json hooks values, the configured uv's path) for the tool name; ValueError when either can't be used."""
	try:
		values = homeconfig.load("hooks")
		uv = tool_paths.toolPath("uv", tool_paths.toolPrograms(homeconfig.load("toolchains"))["uv"], name)
		uvArgs(values)
	except (homeconfig.ConfigError, KeyError, ValueError) as error:
		raise ValueError(f"settings: {error}") from error
	return values, uv


def overlayTree(source, target, exclude):
	"""Copy the directory source to target (a path that doesn't exist yet): the top-level settings.json and every file
	or directory whose name is one of exclude (bare names, matched on every path component) are left out, the rest is
	copied as it is (symlinks as links). Returns target."""
	skipped = set(exclude)

	def ignore(directory, names):
		top = os.path.realpath(directory) == os.path.realpath(source)
		return [n for n in names if n in skipped or (top and n == "settings.json")]

	return shutil.copytree(source, target, symlinks=True, ignore=ignore)


def suiteEnv():
	"""This process's environment without the variables a draft's suite runs without (UNSET)."""
	return {k: v for k, v in os.environ.items() if k not in UNSET}


def strictEnv(environ, gateSandbox, home):
	"""The strict profile's environment (run-suite.py --profile strict): the names of the gate's env_pass that environ
	has, then the gate's env_set (which wins), and HOME = home: nothing else, so no session, worker, git or flow
	variable and not the person's HOME reaches the suite."""
	passed = {name: environ[name] for name in gateSandbox["env_pass"] if name in environ}
	return {**passed, **gateSandbox["env_set"], "HOME": home}


def uvCacheDir(uv):
	"""What the configured uv prints for `uv cache dir` (the suite's HOME is a fresh one, so --offline needs its cache
	named); ValueError when uv can't say."""
	try:
		done = subprocess.run([uv, "cache", "dir"], capture_output=True, text=True, timeout=60, check=False)
	except (OSError, subprocess.SubprocessError) as error:
		raise ValueError(f"`uv cache dir` can't run: {error}") from error
	cache = done.stdout.strip()
	if done.returncode != 0 or not cache:
		raise ValueError(f"`uv cache dir` exited {done.returncode} and printed {cache!r}")
	return cache


def suiteArgv(values, uv, tests, workers, name):
	"""The suite's argv: the limits, the configured uv with suite_uv_args, tests, -n workers, no worker restart."""
	return limited(values, name, [uv, *uvArgs(values), tests, "-n", str(workers), "--max-worker-restart", "0"])
