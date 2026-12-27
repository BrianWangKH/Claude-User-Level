"""The Landlock rules themselves: the kernel calls that limit this process, and a program that sets them and becomes a command.

landlock.py decides the paths and uses restrictProcess before a role starts. Inside the gate sandbox the red-check runs this
file as a program in front of the test command (landlock.commandPrefix):
  python3 -I -S -B landlock_rules.py [--rw <path> | --ro <path>]... -- <command...>
It grants write, read and execute under each --rw path, read and execute under each --ro path, denies everything else, and
becomes the command (exec, by way of the fixed /usr/bin/env, which finds it on PATH). A path the sandbox does not show is skipped: that only withholds access. The rules are added to
those the process is under already; a process can never drop one.
Standard library only: the sandbox shows it nothing else of the driver.
Fails: closed. No Landlock ABI 3, a rule the kernel refuses or a broken command line: the reason on stderr, exit code 126 (the
shell's code for a program that can't be executed, gate_sandbox not_started_exit_codes), and the command never ran.
The kernel ABI constants below are fixed by the Linux uapi header <linux/landlock.h>.
"""

import ctypes
import os
import stat
import sys

SYS_LANDLOCK_CREATE_RULESET = 444  # x86_64 syscall numbers
SYS_LANDLOCK_ADD_RULE = 445
SYS_LANDLOCK_RESTRICT_SELF = 446
CREATE_RULESET_VERSION = 1 << 0
RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38
# Filesystem access rights of the uapi (ABI 3 or later).
ACCESS_EXECUTE = 1 << 0
ACCESS_READ_FILE = 1 << 2
ACCESS_READ_DIR = 1 << 3
ACCESS_TRUNCATE = 1 << 14
ACCESS_WRITE = (
	(1 << 1)   # WRITE_FILE
	| (1 << 4)  # REMOVE_DIR
	| (1 << 5)  # REMOVE_FILE
	| (1 << 6)  # MAKE_CHAR
	| (1 << 7)  # MAKE_DIR
	| (1 << 8)  # MAKE_REG
	| (1 << 9)  # MAKE_SOCK
	| (1 << 10)  # MAKE_FIFO
	| (1 << 11)  # MAKE_BLOCK
	| (1 << 12)  # MAKE_SYM
	| (1 << 13)  # REFER: rename between writable directories (tool environment creation)
	| ACCESS_TRUNCATE
)
ACCESS_READ = ACCESS_READ_FILE | ACCESS_READ_DIR | ACCESS_EXECUTE
ACCESS_HANDLED = ACCESS_WRITE | ACCESS_READ  # everything not granted by a rule is denied
ACCESS_FILE_ONLY = ACCESS_READ_FILE | ACCESS_EXECUTE | (1 << 1) | ACCESS_TRUNCATE  # the rights a rule on a plain file may carry
MIN_ABI = 3  # the first that mediates file truncation
NOT_STARTED = 126

_libc = ctypes.CDLL(None, use_errno=True)


class RulesetAttr(ctypes.Structure):
	_fields_ = [("handled_access_fs", ctypes.c_uint64)]


class PathBeneathAttr(ctypes.Structure):
	_pack_ = 1
	_fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def _syscall(number, *args):
	result = _libc.syscall(ctypes.c_long(number), *args)
	if result < 0:
		error = ctypes.get_errno()
		raise OSError(error, os.strerror(error))
	return result


def abiVersion():
	"""The Landlock ABI version, or 0 when the kernel has none."""
	try:
		return _syscall(SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(CREATE_RULESET_VERSION))
	except OSError:
		return 0


def _addRule(rulesetFd, path, access):
	"""Grants access under path. A plain file gets only the file rights (the kernel refuses directory rights on it)."""
	parentFd = os.open(path, os.O_PATH | os.O_CLOEXEC)
	try:
		if not stat.S_ISDIR(os.fstat(parentFd).st_mode):
			access &= ACCESS_FILE_ONLY
		rule = PathBeneathAttr(access, parentFd)
		_syscall(SYS_LANDLOCK_ADD_RULE, ctypes.c_int(rulesetFd), ctypes.c_int(RULE_PATH_BENEATH),
			ctypes.byref(rule), ctypes.c_uint32(0))
	finally:
		os.close(parentFd)


def restrictProcess(writablePaths, readablePaths):
	"""Runs in the child before exec: write, read and execute under writablePaths; read and execute under
	readablePaths; everything else denied. Raises OSError when the kernel refuses (the child then never execs)."""
	attr = RulesetAttr(ACCESS_HANDLED)
	rulesetFd = _syscall(SYS_LANDLOCK_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)),
		ctypes.c_uint32(0))
	try:
		for path in writablePaths:
			_addRule(rulesetFd, path, ACCESS_WRITE | ACCESS_READ)
		for path in readablePaths:
			_addRule(rulesetFd, path, ACCESS_READ)
		if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
			error = ctypes.get_errno()
			raise OSError(error, os.strerror(error))
		_syscall(SYS_LANDLOCK_RESTRICT_SELF, ctypes.c_int(rulesetFd), ctypes.c_uint32(0))
	finally:
		os.close(rulesetFd)


def parse(argv):
	"""(writable, readable, command) of the command line (module doc); ValueError when it is broken."""
	grants = {"--rw": [], "--ro": []}
	at = 0
	while at < len(argv) and argv[at] in grants:
		if at + 1 == len(argv):
			raise ValueError(f"{argv[at]} needs a path")
		grants[argv[at]].append(argv[at + 1])
		at += 2
	if at + 1 >= len(argv) or argv[at] != "--":
		raise ValueError("usage: landlock_rules.py [--rw <path> | --ro <path>]... -- <command...>")
	if "=" in argv[at + 1]:
		raise ValueError(f"{argv[at + 1]!r} can't be started: env would read it as a variable")
	return grants["--rw"], grants["--ro"], argv[at + 1:]


def main(argv):
	"""Becomes the command under the rules; returns NOT_STARTED when that failed."""
	try:
		writable, readable, command = parse(argv)
		if abiVersion() < MIN_ABI:
			raise OSError(f"Landlock ABI {MIN_ABI} or higher is required")
		restrictProcess(*([os.path.realpath(path) for path in paths if os.path.exists(path)] for paths in (writable, readable)))
		os.execv("/usr/bin/env", ["/usr/bin/env", "--", *command])
	except (OSError, ValueError, ctypes.ArgumentError) as error:
		sys.stderr.write(f"landlock_rules: nothing was started: {error}\n")
		return NOT_STARTED


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
