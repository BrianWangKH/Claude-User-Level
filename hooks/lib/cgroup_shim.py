"""The program that runs inside a cgroup v2 scope between systemd-run and the sandboxed command (hooks/lib/cgroup_guard.py
builds the line): `python3 -I cgroup_shim.py <fd> <cgroup root> <own cgroup file> --
<command...>`.

It runs the command as its child (never exec: the scope's cgroup is removed when the last process in it leaves, and the
count of processes the kernel killed for running out of memory is read while the scope still exists), and writes two
lines to the report pipe <fd>:
  started <the scope's cgroup path, from <own cgroup file>>   before the command starts
  ended <exit code> <oom_kill>                                  after it ended; the code is 128 + the signal for a
                                                                command a signal ended; oom_kill is the scope's
                                                                memory.events counter, or `unreadable`
and ends with the command's exit code (2 and no end line when the command can't be started). The descriptor is not passed to the command (Popen closes every descriptor but
0-2), so the sandboxed command can't write the report. Standard input, output and error are the command's own.
Stdlib only: it runs with -I and imports nothing from the home. The hook side imports oomKills for the one reading of
the counter (cgroup_guard).
Reads: <own cgroup file>, <root><scope>/memory.events. Writes: the pipe. Fails: a shim that can't tell its scope reports
nothing and exits 2 (the hook sees a command that never started).
"""
import os
import subprocess
import sys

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


def runCommand(command):
	"""The command's exit code: its own, or 128 + the signal that ended it; None when it can't start (said on stderr: the
	sandbox program is the one thing the shim runs, and the hook found it executable before the start)."""
	try:
		# nosemgrep: dangerous-subprocess-use-audit — this shim intentionally execs the already-validated sandbox argv directly.
		code = subprocess.Popen(command).wait()
	except OSError as error:
		sys.stderr.write(f"cgroup_shim: {command[0]!r} can't be started: {error}\n")
		return None
	return SIGNAL_EXIT_BASE - code if code < 0 else code


def main(argv):
	if len(argv) < 6 or argv[4] != "--" or not argv[1].isdigit():
		sys.stderr.write("usage: cgroup_shim.py <report fd> <cgroup root> <own cgroup file> -- <command...>\n")
		return USAGE_ERROR
	fd, root, cgroupFile, command = int(argv[1]), argv[2], argv[3], argv[5:]
	try:
		scope = ownScope(cgroupFile)
	except (OSError, ValueError) as error:
		sys.stderr.write(f"cgroup_shim: the scope can't be told: {error}\n")
		return USAGE_ERROR
	report(fd, f"started {scope}")
	code = runCommand(command)
	if code is None:  # no end report: the hook reads a start without an end as no result
		return USAGE_ERROR
	killed = oomKills(root, scope)
	report(fd, f"ended {code} {UNREADABLE if killed is None else killed}")
	return code


if __name__ == "__main__":
	sys.exit(main(sys.argv))
