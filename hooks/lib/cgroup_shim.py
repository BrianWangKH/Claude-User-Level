"""The program that runs inside a cgroup v2 scope between systemd-run and the sandboxed command (hooks/lib/cgroup_guard.py
builds the line): `python3 -I cgroup_shim.py <fd> <cgroup root> <own cgroup file> [<fd to hand on>...] --
<command...>`.

It runs the command as its child (never exec: the scope's cgroup is removed when the last process in it leaves, and the
count of processes the kernel killed for running out of memory is read while the scope still exists), and writes two
lines to the report pipe <fd>:
  started <the scope's cgroup path, from <own cgroup file>>   before the command starts
  ended <exit code> <oom_kill>                                  after it ended; the code is 128 + the signal for a
                                                                command a signal ended; oom_kill is the scope's
                                                                memory.events counter, or `unreadable`
and ends with the command's exit code (2 and no end line when the command can't be started). When nobody holds the
pipe's read end any more, the hook that started the shim is gone, however it ended: the shim kills the command and ends,
since no stop of the hook's process group reaches this session (endWithReader). The report's descriptor is not passed to the command
(Popen closes every descriptor but 0-2 and the ones named on the line, which bwrap gets for its own report), so the sandboxed
command can't write the report. Standard input, output and error are the command's own.
Stdlib only: it runs with -I and imports nothing from the home. The hook side imports oomKills for the one reading of
the counter (cgroup_guard).
Reads: <own cgroup file>, <root><scope>/memory.events. Writes: the pipe. Fails: a shim that can't tell its scope reports
nothing and exits 2 (the hook sees a command that never started).
"""
import os
import select
import subprocess
import sys
import threading

SIGNAL_EXIT_BASE = 128  # the shell's code for a command a signal ended (POSIX Shell Command Language 2.8.2)
USAGE_ERROR = 2
OOM_COUNTER = "oom_kill"
UNREADABLE = "unreadable"
EVENTS_FILE = "memory.events"


def ownScope(cgroupFile):
	"""The scope's cgroup path ("/user.slice/.../run-1.scope") from a cgroup v2 file ("0::<path>"); ValueError otherwise."""
	with open(cgroupFile, encoding="utf-8") as f:
		lines = [line for line in f.read().splitlines() if line]
	if len(lines) != 1 or not lines[0].startswith("0::/"):
		raise ValueError(f"{cgroupFile} is not a cgroup v2 file with one path: {lines!r}")
	return lines[0][len("0::"):]


def oomKills(root, scope):
	"""The oom_kill counter of the scope's memory.events (under the cgroup file system mounted at root), or None when the
	file can't be read or has no such line."""
	try:
		with open(root + scope + "/" + EVENTS_FILE, encoding="utf-8") as f:
			for line in f.read().splitlines():
				name, _, value = line.partition(" ")
				if name == OOM_COUNTER and value.isdigit():
					return int(value)
	except OSError:
		pass
	return None


def report(fd, line):
	"""One line to the report pipe; a hook that is gone (a closed pipe) leaves nothing to tell."""
	try:
		os.write(fd, (line + "\n").encode())
	except OSError:
		pass


def endWithReader(fd, process):
	"""Kill process (bwrap: its --die-with-parent ends the whole namespace with it) once the report pipe has no reader.
	The kernel reports that as POLLERR on the write end, also for a reader that was gone before this call."""
	pipe = select.poll()
	pipe.register(fd, 0)  # POLLERR is reported without being asked for; nothing else is of interest
	pipe.poll()
	process.kill()


def runCommand(command, fd, handOn):
	"""The command's exit code: its own, or 128 + the signal that ended it; None when it can't start (said on stderr: the
	sandbox program is the one thing the shim runs, and the hook found it executable before the start). It is killed when the
	reader of the report pipe fd is gone (endWithReader, in a thread that ends with the shim). handOn: the descriptors it gets
	besides 0-2."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — this shim intentionally execs the already-validated sandbox argv directly.
		process = subprocess.Popen(command, pass_fds=handOn)
	except OSError as error:
		sys.stderr.write(f"cgroup_shim: {command[0]!r} can't be started: {error}\n")
		return None
	threading.Thread(target=endWithReader, args=(fd, process), daemon=True).start()
	code = process.wait()
	return SIGNAL_EXIT_BASE - code if code < 0 else code


def main(argv):
	end = argv.index("--", 4) if "--" in argv[4:] else len(argv)
	given, command = argv[4:end], argv[end + 1:]
	if not command or not all(number.isdigit() for number in [argv[1], *given]):
		sys.stderr.write("usage: cgroup_shim.py <report fd> <cgroup root> <own cgroup file> [<fd to hand on>...] -- <command...>\n")
		return USAGE_ERROR
	fd, root, cgroupFile, handOn = int(argv[1]), argv[2], argv[3], [int(number) for number in given]
	try:
		scope = ownScope(cgroupFile)
	except (OSError, ValueError) as error:
		sys.stderr.write(f"cgroup_shim: the scope can't be told: {error}\n")
		return USAGE_ERROR
	report(fd, f"started {scope}")
	code = runCommand(command, fd, handOn)
	if code is None:  # no end report: the hook reads a start without an end as no result
		return USAGE_ERROR
	killed = oomKills(root, scope)
	report(fd, f"ended {code} {UNREADABLE if killed is None else killed}")
	return code


if __name__ == "__main__":
	sys.exit(main(sys.argv))
