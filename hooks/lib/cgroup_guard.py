"""Containment of the commands the gates start (qg_common.runCommand): the one place that knows about cgroups and
systemd. Three operations, over a backend that can be replaced:
  detect()  the Containment of this process, decided once: SystemdUserScope when the machine can enforce the limits, else
            NoContainment (cap None, reason why; reason None when hooks cgroup_guard is "off");
  wrap(argv, channel, handOn)  argv run inside a scope of the shared slice: systemd-run --user --scope ... then the shim
            (cgroup_shim.py) then argv, which is the bwrap line unchanged; handOn: the descriptors argv must get, since the
            shim closes every other (bwrap's own report);
  channel() -> Channel  the report pipe: its write end goes to the shim (passFds), its read end is judged by the hook:
            endedVerdict() when the command ended, timeoutVerdict() when the hook's own timeout ran out, called before the
            process group is killed so the scope still exists.
A Verdict is (kind, code, reason): EXITED (the command ended by itself with that code and the scope saw no kill for memory),
TIMED_OUT (the hook's timeout, no memory kill), NO_RESULT (not an observation: a memory kill, a missing or broken report),
NOT_STARTED (no `started` line: the scope never ran the shim). qg_common turns these into its outcomes.

Detection (once per process): hooks cgroup_guard "auto"; cgroup2 mounted at cgroup_root and no v1 hierarchy; the configured
systemd-run, systemctl and cgroup-python (the interpreter of the shim and the probe) are absolute paths of executables, the
interpreter in no temporary directory, cache or virtual environment; more CPUs than cpu_reserve_count; the slice's limits set
(CPUQuota = cap x 100%, MemoryMax = MemTotal x suite_memory_share_factor rounded down to a page, MemorySwapMax) with
systemctl --user set-property --runtime and read back from the slice's cpu.max, memory.max and memory.swap.max while a probe
scope runs under it. Any failure leaves the start as it is without this module (NoContainment with the reason) and
announceOff tells the person once per reason; once detection has passed, a failed start is the caller's NotStarted, never a
run without the limits. The interpreter is never sys.executable: under `uv run` that lies in an environment uv removes when
it ends, and a process that outlives its uv (the driver's detached run) keeps the path of a file that is gone. systemd's
programs get only the configured PATH (cgroup_systemd_path) and the XDG_RUNTIME_DIR of this user. The cgroup is a resource
guard, not a security boundary: the sandbox is unchanged.
Reads: home.json hooks and toolchains, /proc/meminfo, /proc/self/mountinfo and cgroup, the cgroup files.
Writes: the slice's runtime limits (through systemctl); the cgroup-off record and event (announceOff).
Fails: never raises from detect (a failed step is a reason); settings that can't be used leave it off with their key named.
"""
import collections
import json
import os
import posixpath
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import cgroup_shim  # noqa: E402
import homeconfig  # noqa: E402
import report_pipe  # noqa: E402
import suite_ledger  # noqa: E402
import tool_paths  # noqa: E402
from memory_fit import MEMINFO  # noqa: E402

HERE = os.path.dirname(os.path.realpath(__file__))
SHIM = os.path.join(HERE, "cgroup_shim.py")
PROC_CGROUP = "/proc/self/cgroup"  # this process's cgroups; the shim reads the scope's path from the same kind of file
MOUNTINFO = "/proc/self/mountinfo"
RUNTIME_DIR = "/run/user/{uid}"  # XDG_RUNTIME_DIR of a systemd user session (systemd.exec: $XDG_RUNTIME_DIR)
PERCENT_PER_CPU = 100  # CPUQuota=100% is one CPU
CPU_PERIOD_US = 100000  # the cpu.max period systemd sets (CPUQuotaPeriodSec default 100 ms); quota = cap x period
TEMP_DIRS = ("/tmp", "/var/tmp", "/dev/shm")  # FHS 3.0 and the kernel's shared memory: what is in them may be removed any time
CACHE_TAG = "CACHEDIR.TAG"  # marks a cache directory (bford.info/cachedir); uv writes one in its cache
VENV_FILE = "pyvenv.cfg"  # in the root of a virtual environment, uv's temporary ones too (PEP 405)
SLICE_FILES = ("cpu.max", "memory.max", "memory.swap.max")  # the slice's limit files, in the order of the limits
PYTHON_KEY = "cgroup-python"  # toolchains tools: the interpreter of the shim and the probe
MAX_LINKS = 40  # the kernel's own bound on the links of one path (path_resolution(7))
CGROUP2 = "cgroup2"
OFF = "off"
AUTO = "auto"
KIND = "cgroup-off"  # the state kind and the wt event kind of the notice (state-registry, wt_events)
STARTED = "started"
ENDED = "ended"
MAX_EXIT_CODE = 255  # the most a process's exit status can be

EXITED, TIMED_OUT, NO_RESULT, NOT_STARTED = "exited", "timed_out", "no_result", "not_started"
Verdict = collections.namedtuple("Verdict", "kind code reason")

# The probe command: prints the slice's three limit files (read under the scope's parent, its slice) as a JSON list.
READ_SLICE = ("import json, os, sys\n"
	"root, cgroupFile = sys.argv[1:3]\n"
	"own = open(cgroupFile).read().strip().split('::', 1)[1]\n"
	"base = root + os.path.dirname(own)\n"
	"print(json.dumps([open(base + '/' + name).read().strip() for name in " + repr(SLICE_FILES) + "]))\n")


class Channel(report_pipe.ReportPipe):
	"""The report pipe of one run. The write end goes to the shim (passFds) and is closed here once the shim has started
	(closeWrite), so the read end ends when the shim does. root: where the cgroup files are."""

	def __init__(self, root):
		super().__init__()
		self.root = root

	def scope(self):
		"""(scope path, None) from the `started` line, (None, Verdict) when it is missing (NOT_STARTED) or broken (NO_RESULT)."""
		lines = self.lines()
		if not lines:
			return None, Verdict(NOT_STARTED, None, "the scope reported no start")
		word, _, path = lines[0].partition(" ")
		if word != STARTED or not path.startswith("/") or ".." in path.split("/") or " " in path:
			return None, Verdict(NO_RESULT, None, f"the start report is broken: {lines[0][:100]!r}")
		return path, None

	def endedVerdict(self):
		"""The Verdict of a command that ended (module doc)."""
		scope, verdict = self.scope()
		if verdict:
			return verdict
		lines = self.lines()
		if len(lines) == 1:
			return Verdict(NO_RESULT, None, "the shim reported no end")
		fields = lines[1].split(" ")
		if len(lines) > 2 or len(fields) != 3 or fields[0] != ENDED or not fields[1].isdigit() or int(fields[1]) > MAX_EXIT_CODE:
			return Verdict(NO_RESULT, None, f"the end report is broken: {' | '.join(lines[1:3])[:100]!r}")
		if not fields[2].isdigit():
			return Verdict(NO_RESULT, None, "the scope's memory events could not be read")
		killed = int(fields[2])
		if killed > 0:
			return Verdict(NO_RESULT, None, f"{killed} process(es) of the command were killed for running out of memory")
		return Verdict(EXITED, int(fields[1]), None)

	def timeoutVerdict(self):
		"""The Verdict of a command whose time ran out; read before it is killed (the scope is gone after)."""
		scope, verdict = self.scope()
		if verdict:
			return verdict
		killed = cgroup_shim.oomKills(self.root, scope)
		if killed is None:
			return Verdict(NO_RESULT, None, "timed out, and the scope's memory events could not be read")
		if killed > 0:
			return Verdict(NO_RESULT, None, f"timed out after {killed} process(es) were killed for running out of memory")
		return Verdict(TIMED_OUT, None, None)


class NoContainment:
	"""Commands start as they do without this module: no scope, no report, the ledger unchanged. reason: why (None when
	hooks cgroup_guard is "off", which is the person's choice and is not announced)."""
	cap = None

	def __init__(self, reason=None):
		self.reason = reason

	def wrap(self, argv, channel, handOn=()):
		return list(argv)

	def channel(self):
		return None

	def env(self):
		return None


class SystemdUserScope:
	"""Each command in its own transient scope under the shared slice (systemd-run --user --scope). cap: the CPUs the
	slice allows, which the suite ledger budgets from."""
	reason = None

	def __init__(self, cap, config):
		self.cap, self.systemdRun, self.python = cap, config["systemdRun"], config["python"]
		self.slice, self.root, self.path = config["slice"], config["root"], config["path"]

	def env(self):
		return {"PATH": self.path, "XDG_RUNTIME_DIR": RUNTIME_DIR.format(uid=os.getuid())}

	def channel(self):
		return Channel(self.root)

	def wrap(self, argv, channel, handOn=()):
		return [self.systemdRun, "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
			f"--slice={self.slice}", "-p", "OOMPolicy=continue", self.python, "-I", SHIM, str(channel.writeFd), self.root,
			PROC_CGROUP, *map(str, handOn), "--", *argv]


def number(values, key, minimum):
	value = values[key]
	if isinstance(value, bool) or not isinstance(value, (int, float)) or value < minimum:
		raise ValueError(f"hooks {key} must be a number of at least {minimum}, got {value!r}")
	return value


def settings():
	"""The containment's settings from home.json hooks and toolchains tools, checked: None when hooks cgroup_guard is "off";
	ValueError naming the bad key (KeyError for a missing one, ConfigError from the loader)."""
	values = homeconfig.load("hooks")
	mode = values["cgroup_guard"]
	if mode not in (AUTO, OFF):
		raise ValueError(f"hooks cgroup_guard must be {AUTO!r} or {OFF!r}, got {mode!r}")
	if mode == OFF:
		return None
	sliceName, root = values["cgroup_slice"], values["cgroup_root"]
	if not isinstance(sliceName, str) or not sliceName.endswith(".slice") or "/" in sliceName:
		raise ValueError(f"hooks cgroup_slice must be a name ending in .slice, got {sliceName!r}")
	if not isinstance(root, str) or not os.path.isabs(root):
		raise ValueError(f"hooks cgroup_root must be an absolute path, got {root!r}")
	path = values["cgroup_systemd_path"]
	if not isinstance(path, str) or not path:
		raise ValueError(f"hooks cgroup_systemd_path must be a non-empty PATH string, got {path!r}")
	tools = tool_paths.toolPrograms(homeconfig.load("toolchains"))
	return {"reserve": int(number(values, "cpu_reserve_count", 0)), "swap": int(number(values, "cgroup_memory_swap_max_bytes", 0)),
		"slice": sliceName, "root": root, "path": path, "probeSeconds": number(values, "cgroup_probe_timeout_seconds", 1e-9),
		"systemdRun": tools["systemd-run"], "systemctl": tools["systemctl"], "python": tools[PYTHON_KEY],
		"share": suite_ledger.settings()["share"]}


def mountProblem(root):
	"""Why root is not a cgroup v2 file system this process is the only layout of, or None."""
	with open(MOUNTINFO, encoding="utf-8") as f:
		mounts = [line.partition(" - ") for line in f.read().splitlines()]
	if not any(len(left.split()) > 4 and left.split()[4] == root and right.split()[:1] == [CGROUP2] for left, _, right in mounts):
		return f"{root} is not a cgroup v2 mount ({MOUNTINFO})"
	with open(PROC_CGROUP, encoding="utf-8") as f:
		layout = [line for line in f.read().splitlines() if line]
	if len(layout) != 1 or not layout[0].startswith("0::"):
		return f"this process is in a cgroup v1 or hybrid layout ({PROC_CGROUP}: {len(layout)} lines)"
	return None


def toolProblem(path, key):
	if not os.path.isabs(path):
		return f"toolchains tools.{key} must be an absolute path, got {path!r}"
	if not os.path.isfile(path) or not os.access(path, os.X_OK):
		return f"{path} (toolchains tools.{key}) is not an executable file"
	return None


def linkSteps(path):
	"""path, then what each symbolic link of its last part names, then the resolved path."""
	steps = [path]
	while os.path.islink(steps[-1]) and len(steps) <= MAX_LINKS:
		steps.append(os.path.normpath(os.path.join(os.path.dirname(steps[-1]), os.readlink(steps[-1]))))
	return [*steps, os.path.realpath(path)]


def unstablePlace(path):
	"""Why a program at path (or at a step of its links) may be removed while this process runs, or None."""
	for step in linkSteps(path):
		folder = os.path.dirname(step)
		if os.path.isfile(os.path.join(os.path.dirname(folder), VENV_FILE)):
			return f"{step} is in a virtual environment"
		while folder != os.path.dirname(folder):
			if folder in TEMP_DIRS:
				return f"{step} is in the temporary directory {folder}"
			if os.path.isfile(os.path.join(folder, CACHE_TAG)):
				return f"{step} is in the cache directory {folder}"
			folder = os.path.dirname(folder)
	return None


def pythonProblem(path):
	"""Why the shim and the probe can't be started with path, or None. Its version is not asked: the probe runs the shim."""
	why = toolProblem(path, PYTHON_KEY)
	if why:
		return why
	place = unstablePlace(path)
	return place and f"{path} (toolchains tools.{PYTHON_KEY}) can disappear while a process runs: {place}"


def sliceLimits(config, cap):
	"""The slice's limits as the kernel's files show them, in SLICE_FILES order: [cpu.max, memory.max, memory.swap.max];
	memory is MemTotal x share rounded down to a page. OSError or ValueError when MemTotal can't be read."""
	with open(MEMINFO, encoding="utf-8") as f:
		totalKb = suite_ledger.memTotalKb(f.read())
	page = os.sysconf("SC_PAGE_SIZE")
	memory = int(totalKb * 1024 * config["share"]) // page * page
	return [f"{cap * CPU_PERIOD_US} {CPU_PERIOD_US}", str(memory), str(config["swap"])]


def lastLines(text):
	return " | ".join(text.strip().splitlines()[-2:])[:300]


def run(argv, config, **kwargs):
	"""(True, stdout, None) when argv ended with 0 within the probe timeout, else (False, None, why: the tool's own last
	lines)."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — argv is built from the fixed cgroup probe and executed without a shell.
		done = subprocess.run(argv, capture_output=True, text=True, timeout=config["probeSeconds"],
			stdin=subprocess.DEVNULL, **kwargs)
	except (OSError, subprocess.TimeoutExpired) as error:
		return False, None, f"{os.path.basename(argv[0])}: {error}"
	if done.returncode != 0:
		return False, None, f"{os.path.basename(argv[0])} exit {done.returncode}: {lastLines(done.stdout + done.stderr)}"
	return True, done.stdout, None


def probe(guard, limits, config):
	"""Why the slice doesn't hold the limits, or None: a scope started with guard.wrap on a command that prints the slice's
	files must report started under the slice and read back the limits that were set."""
	channel = guard.channel()
	try:
		command = guard.wrap([guard.python, "-I", "-c", READ_SLICE, config["root"], PROC_CGROUP], channel)
		ok, out, why = run(command, config, env=guard.env(), pass_fds=channel.passFds)
		channel.closeWrite()
		if not ok:
			return f"the probe scope didn't run ({why})"
		scope, verdict = channel.scope()
		if verdict or posixpath.basename(posixpath.dirname(scope)) != config["slice"]:
			return f"the probe scope is not under {config['slice']} ({verdict.reason if verdict else scope})"
		ended = channel.endedVerdict()
		if ended.kind != EXITED or ended.code != 0:
			return f"the probe scope's report: {ended.reason or ended.kind}"
		try:
			read = json.loads(out)
		except ValueError:
			return f"the probe printed no limits: {out[:100]!r}"
		if read != limits:
			return f"the slice's {', '.join(SLICE_FILES)} are {read}, not the {limits} that were set"
		return None
	finally:
		channel.close()


def problem(config):
	"""(the SystemdUserScope, None) when the machine can enforce the limits, else (None, why)."""
	cpus = suite_ledger.cpuCount()
	cap = cpus - config["reserve"]
	if cap < 1:
		return None, f"{cpus} CPU(s) are available and cpu_reserve_count keeps {config['reserve']}"
	why = (mountProblem(config["root"]) or toolProblem(config["systemdRun"], "systemd-run")
		or toolProblem(config["systemctl"], "systemctl") or pythonProblem(config["python"]))
	if why:
		return None, why
	guard = SystemdUserScope(cap, config)
	limits = sliceLimits(config, cap)
	properties = [f"CPUQuota={cap * PERCENT_PER_CPU}%", f"MemoryMax={limits[1]}", f"MemorySwapMax={limits[2]}"]
	ok, _, why = run([config["systemctl"], "--user", "set-property", "--runtime", config["slice"], *properties], config,
		env=guard.env())
	if not ok:
		return None, f"the slice's limits can't be set ({why})"
	why = probe(guard, limits, config)
	return (None, why) if why else (guard, None)


_detected = []


def detect():
	"""The containment of this process (module doc), decided on the first call."""
	if not _detected:
		_detected.append(decide())
	return _detected[0]


def decide():
	try:
		config = settings()
		if config is None:
			return NoContainment()
		guard, why = problem(config)
	except (ValueError, KeyError, OSError, homeconfig.ConfigError) as error:
		return NoContainment(f"settings or system files can't be used: {error}")
	return guard or NoContainment(why)


def mainDir():
	"""The main checkout for the notice (WT_MAIN_DIR, else the session's repository), None when neither is known."""
	import hookio

	given = homeconfig.env("WT_MAIN_DIR")
	if given:
		return given
	try:
		return hookio.Hook({}).mainRoot()
	except (hookio.RootError, homeconfig.ConfigError):
		return None


def announceOff(guard, main):
	"""Tell the person once per reason that the containment is not on (wt_controls.announceOnce: state kind and event
	cgroup-off, topic "config"); nothing for a guard that is on or switched off. A main checkout that is unknown or a
	record that can't be written (a sandboxed caller) puts the text on stderr instead; never raises."""
	if guard.reason is None:
		return
	text = f"cgroup containment is off: {guard.reason} (the gates' commands run without CPU and memory limits)"
	try:
		if main is None:
			raise OSError("no main checkout")
		import wt_controls

		wt_controls.announceOnce(main, KIND, KIND, [text])
	except Exception as error:  # a notice must never stop a run; the text still reaches stderr
		sys.stderr.write(f"cgroup_guard: {text} (not announced: {error})\n")
