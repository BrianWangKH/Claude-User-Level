"""The sandbox of the environment tests: one bubblewrap in which a test can start a bubblewrap of its own.

The gates' sandbox can't be used, because it closes the calls a nested one needs. This one opens them and is stricter where it
can be. Its root is empty but for what the profile names (home.json driver_environment_profiles): the system read-only, a
fresh /proc and /dev, the copy of the commit at /source read-only, uv and the wheels below /tools. So the home, the
credentials, the sockets below /run and the driver's state are not hidden: they are not there. No network, its own pid, ipc and
user namespace, a cleared environment. The writable directories (/work, /tmp, /dev/shm) are in memory with a size the kernel
holds; the command starts in /work after the copy was put there. The one writable file of the host is the report.

The copy comes from git, so it has no built program. The ones the profile names (programs) are mounted read-only, each file alone,
where the home in the copy looks for them. It is this home's own build, never one of the topic: givenOf.

The filter is the gates' own, built by the coverage-gate binary with this sandbox's differences (gate_sandbox
seccomp_<policy>_*); no filter is made here. The gates' sandbox switches nested user namespaces off with --disable-userns;
this one alone leaves that out, as nesting is what it is for. No Landlock rules around it: a process under them can't mount.

argvOf is a pure function; machineOf and starterOf read the machine. Unavailable: the environment can't be had here.
"""

import hashlib
import os
import subprocess
from typing import NamedTuple

from driver import environment_config, project_test_command, verification_modes

SOURCE, WORK, REPORT, UV, WHEELS = "/source", "/work", "/report.xml", "/tools/uv", "/tools/wheels"
COPY_FAILED = 97  # no exit code of a test runner: the copy did not fit into /work
COPY = f'cp -a {SOURCE}/. {WORK}/ || exit {COPY_FAILED}; exec "$@"'
NAMESPACES = ["--unshare-user", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try"]


class Unavailable(environment_config.EnvironmentFault):
	"""This machine can't give the environment now: no run, and no record."""

	def __init__(self, reason):
		super().__init__(f"environment not available: {reason}")


class Places(NamedTuple):
	"""Host paths that are mounted."""
	source: str
	report: str
	uv: str
	wheels: str
	programs: tuple = ()  # (host path, path in the sandbox) of each built program


class Given(NamedTuple):
	"""A built program of this home as it is now."""
	path: str
	sha256: str


class Machine(NamedTuple):
	"""What this machine has of the names of a profile."""
	links: dict  # path -> its target
	directories: set
	etc: list


class Need(NamedTuple):
	host: int  # bytes in the host's memory directory
	total: int


def inside(command):
	"""A kind's command with the tools' paths in the sandbox."""
	return [item.replace("{uv}", UV).replace("{wheels}", WHEELS) for item in command]


def systemMounts(settings, machine):
	"""(host path, path in the sandbox) of what the sandbox has of this machine's system."""
	mounts = [(path, path) for path in settings["read_only"]]
	mounts += [(path, path) for path in settings["links"] if path in machine.directories]
	return mounts + [(f"/etc/{name}", f"/etc/{name}") for name in machine.etc]


def argvOf(settings, places, machine, starter, command, statusFd=None):
	"""The whole line: starter (the filter's program and bwrap), the sandbox of settings, and command in the copy. statusFd: the
	descriptor bwrap reports to (qg_common.BwrapStatus), None in a line that is only described."""
	report = [] if statusFd is None else ["--json-status-fd", str(statusFd)]
	args = [*starter, *report, *NAMESPACES, "--die-with-parent", "--new-session", "--clearenv"]
	for source, target in [*systemMounts(settings, machine), (places.uv, UV), (places.wheels, WHEELS), (places.source, SOURCE)]:
		args += ["--ro-bind", source, target]
	for path, target in machine.links.items():
		args += ["--symlink", target, path]
	args += ["--proc", "/proc", "--dev", "/dev", "--bind", places.report, REPORT]
	for path, key in ((WORK, "work_max_bytes"), ("/tmp", "tmp_max_bytes"), ("/dev/shm", "shm_max_bytes")):
		args += ["--size", str(settings[key]), "--tmpfs", path]
	for source, target in places.programs:  # over the memory at /work, and before the copy is put around them
		args += ["--ro-bind", source, target]
	for name, value in settings["env"].items():
		args += ["--setenv", name, value]
	# bwrap keeps / and /dev in memory of its own, without a size: nothing may be written there
	return [*args, "--remount-ro", "/dev", "--remount-ro", "/", "--chdir", WORK, "--", "/bin/sh", "-c", COPY, "sh", *command]


def machineOf(settings):
	links = {path: os.readlink(path) for path in settings["links"] if os.path.islink(path)}
	directories = {path for path in settings["links"] if path not in links and os.path.isdir(path)}
	return Machine(links, directories, [name for name in settings["etc"] if os.path.exists(f"/etc/{name}")])


def starterOf(settings):
	"""The start of the line: the coverage-gate binary, which becomes the configured bwrap under the profile's filter."""
	qg = project_test_command.hookLibrary()
	gateSandbox = environment_config.homeSection("gate_sandbox")
	problem = qg.bwrapProblem(gateSandbox) or qg.coverageGateProblem(qg.coverageGate())
	if problem:
		raise Unavailable(problem)
	return [qg.coverageGate(), qg.SECCOMP_EXEC, "--for", settings["seccomp_policy"], gateSandbox["bwrap_path"]]


def hashOf(path):
	with open(path, "rb") as file:
		return hashlib.file_digest(file, "sha256").hexdigest()


def builtPath(name):
	"""The file of a built program of this home, by the setting the driver itself uses. EnvironmentFault for one that is not built."""
	root = project_test_command.hookLibrary().homepath.HOME_ROOT
	path = os.path.join(root, environment_config.homeSection("driver")[environment_config.binaryKey(name)])
	if not (os.path.isfile(path) and os.access(path, os.X_OK)):
		raise environment_config.EnvironmentFault(f"{path} is not an executable file (build it: python3 hooks/tools/build-gates.py {name})")
	return path


def givenOf(kind):
	"""{name: Given} of the built programs kind gives. Unavailable for one that is not built."""
	try:
		paths = {name: builtPath(name) for name in sorted({program.name for program in kind.programs})}
	except environment_config.EnvironmentFault as error:
		raise Unavailable(str(error)) from error
	return {name: Given(path, hashOf(path)) for name, path in paths.items()}


def checkFree(programs, source, holder):
	"""The places of the built programs are free in the copy source, and no symlink leads there. Its own file would be hidden, or run
	in place of the given program. holder: what the message calls the copy."""
	for program in programs:
		folders = program.place.split("/")
		for count in range(1, len(folders) + 1):
			path = "/".join(folders[:count])
			there = os.path.join(source, path)
			if os.path.lexists(there) and (count == len(folders) or os.path.islink(there) or not os.path.isdir(there)):
				raise environment_config.EnvironmentFault(
					f"{holder} has a file of its own at {path}, where the driver puts the built {program.name}")


def mountsOf(kind, given):
	return [(given[program.name].path, f"{WORK}/{program.place}") for program in kind.programs]


def bwrapVersion(path):
	# nosemgrep: dangerous-subprocess-use-audit — asks the configured bwrap for its version with argv and shell=False.
	done = subprocess.run([path, "--version"], capture_output=True, text=True, check=False, timeout=10)
	return done.stdout.strip()


def isolationOf(kind, machine, starter, versionOf=bwrapVersion):
	"""What a record says about the sandbox. The line's hash leaves out the run's own paths; the filter's covers what it is
	built from: the binary that builds it and the lists of the policy."""
	given = {program.name: Given(f"<{program.name}>", "") for program in kind.programs}
	names = Places("<source>", "<report>", "<uv>", "<wheels>", mountsOf(kind, given))
	gateSandbox = environment_config.homeSection("gate_sandbox")
	lists = {key: value for key, value in gateSandbox.items() if key.startswith("seccomp_")
		and (kind.settings["seccomp_policy"] in key or key in ("seccomp_denied_syscalls", "seccomp_allowed_socket_families"))}
	return {"profile": kind.profile, "argv_sha256": verification_modes.digest(argvOf(kind.settings, names, machine, starter[1:], [])),
		"filter_sha256": verification_modes.digest({"builder": hashOf(starter[0]), "lists": lists}), "bwrap": versionOf(starter[-1]),
		"kernel": os.uname().release}


def memoryNeed(settings):
	"""One side's need: on the host the copy, the report and the output; in the sandbox its writable directories."""
	host = settings["work_max_bytes"] + 2 * settings["file_max_bytes"]
	return Need(host, host + sum(settings[key] for key in ("work_max_bytes", "tmp_max_bytes", "shm_max_bytes")))


def checkMemory(settings, availableBytes, freeBytes, directory):
	"""Unavailable when one side would not fit. Nothing falls back to a disk."""
	need = memoryNeed(settings)
	if availableBytes < need.total:
		raise Unavailable(f"{need.total} bytes of memory are needed, {availableBytes} are available")
	if freeBytes < need.host:
		raise Unavailable(f"{need.host} bytes are needed in {directory}, {freeBytes} are free")
