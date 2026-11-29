"""Where the hook suite's temporary files go (hooks/tools/run-suite.py only calls this): on disk, or in a capped,
cleaned directory in memory. home.json hooks suite_tmp, suite_tmp_memory_dir, suite_tmp_memory_max_kb,
suite_tmp_watch_seconds.

choose(who): None for disk (nothing is made, TMPDIR is not changed, nothing is watched), else the Memory settings.
Refused, never a fall back to disk: any homeconfig.problems() (every problem key listed, whichever key it is),
suite_tmp other than "disk" or "memory", a limit or interval that is not a number above 0. The variable
HOME_SUITE_TMP_FORCE_DISK, non-empty, makes the answer disk after those checks;
it can't turn memory on.

prepare(memory, who): None for None, else the Run of this suite. In order:
1. the configured directory, resolved (realpath): absolute, an existing directory, on a tmpfs, writable. The
   filesystem type is that of the mount whose major:minor is the directory's device (os.stat st_dev) in
   /proc/self/mountinfo, never the one a path prefix picks (that can be a covered mount); no such mount: refused.
2. <dir>/home-suite-tmp-<uid>/, made 0700: a real directory (no symlink) of this user that group and others can't
   write (the configured directory may be writable by everyone).
3. under a lock on it: the runs that ended are swept (qg_common.sweepEndedRuns), and every directory or lock file of
   an ended run still there is named on stderr.
4. the free space is at least the limit (after the sweep, so what ended runs held counts as free).
5. a new run directory with its lock (qg_common.newRunDir). The launcher passes the lock's descriptor to the suite, so
   a launcher that is killed leaves a directory no other run removes while the suite runs.

Run.watch() starts the Watcher: one walk of the run directory after another, suite_tmp_watch_seconds between the end
of one and the start of the next, summing st_blocks * 512. Run.stopReason() (for suite_command.runSuite) says why
the suite must stop: the sum passed the limit, the directory can't be measured, or the watcher's thread ended on its
own. This is a sampled limit: between two samples the suite can pass it (the tmpfs's size stays the hard limit), and
a suite whose launcher was killed is not watched.

Run.close(): stops and joins the watcher, says the peak, the limit, the walks and the unreadable directories met,
removes the run directory (always, after a failed run too: memory mode keeps no run's files) and names what is
still there. It returns the stop reason, also one the last walk found after the suite had ended.
"""

import errno
import fcntl
import os
import stat
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import headless_tmp  # noqa: E402
import homeconfig  # noqa: E402
import qg_common  # noqa: E402

DISK, MEMORY = "disk", "memory"
FORCE_DISK = "HOME_SUITE_TMP_FORCE_DISK"
MODE_KEY, DIR_KEY = "suite_tmp", "suite_tmp_memory_dir"
MAX_KEY, WATCH_KEY = "suite_tmp_memory_max_kb", "suite_tmp_watch_seconds"
MOUNTINFO = "/proc/self/mountinfo"
PARENT_NAME = "home-suite-tmp-{uid}"
OTHERS_WRITE = stat.S_IWGRP | stat.S_IWOTH
BYTES_PER_KB = 1024
BYTES_PER_MB = 1024 * 1024
BLOCK_BYTES = 512  # the unit of st_blocks (stat(2))
OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# a walk meets these when the suite changes its files under it: an entry gone, or no longer a directory
CHANGED = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
UNREADABLE = (errno.EACCES, errno.EPERM)  # a directory a test made unreadable


class Refused(ValueError):
	"""The settings or the memory directory can't be used (module doc): nothing runs."""


class Memory:
	"""The settings of a memory run, as configured."""

	def __init__(self, directory, maxKb, watchSeconds):
		self.directory = directory
		self.maxKb = maxKb
		self.watchSeconds = watchSeconds


def asMb(count):
	"""count bytes as the megabytes a message shows."""
	return f"{count / BYTES_PER_MB:.1f} MB"


def positive(values, key):
	value = values[key]
	if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
		raise Refused(f"hooks.{key} must be a number above 0, got {value!r}")
	return value


def choose(who):
	"""None (disk) or Memory (module doc); Refused. homeconfig's ConfigError passes through."""
	found = homeconfig.problems()
	if found:
		raise Refused(f"{homeconfig.path(homeconfig.LOCAL)} has problems: "
			+ "; ".join(f"{p['key']} ({p['why']})" for p in found))
	values = homeconfig.load("hooks")
	mode = values[MODE_KEY]
	if mode not in (DISK, MEMORY):
		raise Refused(f"hooks.{MODE_KEY} must be \"{DISK}\" or \"{MEMORY}\", got {mode!r}")
	maxKb, watchSeconds = positive(values, MAX_KEY), positive(values, WATCH_KEY)
	if homeconfig.env(FORCE_DISK):
		sys.stderr.write(f"{who}: {FORCE_DISK} is set: the suite's temporary files stay on disk "
			f"(hooks.{MODE_KEY} is \"{mode}\")\n")
		return None
	return Memory(values[DIR_KEY], maxKb, watchSeconds) if mode == MEMORY else None


def deviceOf(path):
	return os.stat(path).st_dev


def freeBytes(path):
	found = os.statvfs(path)
	return found.f_bavail * found.f_frsize


def filesystemType(device, mountinfo):
	"""The filesystem type of the mount with device's major:minor in the text of a mountinfo file (proc(5): the third
	field; the type is the field after the "-" that ends the optional fields); None when there is none."""
	wanted = f"{os.major(device)}:{os.minor(device)}"
	for line in mountinfo.splitlines():
		fields = line.split()
		if len(fields) > 6 and fields[2] == wanted and "-" in fields[6:]:
			at = fields.index("-", 6) + 1
			if at < len(fields):
				return fields[at]
	return None


def memoryDirectory(configured):
	"""configured resolved, checked (module doc, 1); Refused."""
	if not os.path.isabs(configured):
		raise Refused(f"hooks.{DIR_KEY} must be an absolute path, got {configured!r}")
	real = os.path.realpath(configured)
	if not os.path.isdir(real):
		raise Refused(f"hooks.{DIR_KEY}: {real} is not an existing directory")
	with open(MOUNTINFO, encoding="utf-8", errors="surrogateescape") as f:
		kind = filesystemType(deviceOf(real), f.read())
	if kind != "tmpfs":
		found = "no mount of its device is listed" if kind is None else f"it is on {kind}"
		raise Refused(f"hooks.{DIR_KEY}: {real} is not on a tmpfs ({found} in {MOUNTINFO})")
	if not os.access(real, os.W_OK | os.X_OK):
		raise Refused(f"hooks.{DIR_KEY}: {real} is not writable")
	return real


def ownParent(directory):
	"""The user's directory under directory, made and checked (module doc, 2); Refused."""
	parent = os.path.join(directory, PARENT_NAME.format(uid=os.getuid()))
	try:
		os.mkdir(parent, 0o700)
	except FileExistsError:
		pass
	try:
		headless_tmp.ownRealDir(parent)
	except headless_tmp.TmpDirError as error:
		raise Refused(f"hooks.{DIR_KEY}: {error}") from error
	if os.lstat(parent).st_mode & OTHERS_WRITE:
		raise Refused(f"hooks.{DIR_KEY}: {parent} is writable by group or others: refused")
	return parent


def leftovers(parent):
	"""The directories and lock files still under parent of runs that ended (their lock can be taken)."""
	left = []
	for name in sorted(os.listdir(parent)):
		if not (name.startswith(qg_common.RUN_PREFIX) and name.endswith(qg_common.RUN_LOCK_SUFFIX)):
			continue
		lockPath = os.path.join(parent, name)
		try:
			fd = os.open(lockPath, os.O_RDWR | os.O_NOFOLLOW)
		except OSError:  # a link, or gone meanwhile
			continue
		try:
			fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
			left += [p for p in (lockPath[:-len(qg_common.RUN_LOCK_SUFFIX)], lockPath) if os.path.lexists(p)]
		except BlockingIOError:  # held: its run is live
			pass
		finally:
			os.close(fd)
	return left


def sweep(parent, who):
	"""Sweep the ended runs and name what stayed (module doc, 3), both under the lock newRunDir takes on parent, so a
	lock file another launcher has made but not yet locked is never taken for a leftover."""
	parentFd = os.open(parent, OPEN_DIR)
	try:
		fcntl.flock(parentFd, fcntl.LOCK_EX)
		qg_common.sweepEndedRuns(parent)
		for path in leftovers(parent):
			sys.stderr.write(f"{who}: left by a run that ended, not removed: {path}\n")
	finally:
		os.close(parentFd)


def usage(dirFd):
	"""(bytes, unreadable directories) of what is below the open directory dirFd. Every entry is looked at without
	following a link, and a directory is entered only through a descriptor opened with O_NOFOLLOW, so one swapped for
	a link meanwhile is not walked. An entry that vanished or changed its type is skipped; a directory below that
	can't be read is skipped and counted. Any other error, and one on dirFd itself that is not an entry's, raises."""
	total, unreadable = 0, 0
	for name in os.listdir(dirFd):
		try:
			info = os.stat(name, dir_fd=dirFd, follow_symlinks=False)
		except FileNotFoundError:
			continue
		total += info.st_blocks * BLOCK_BYTES
		if not stat.S_ISDIR(info.st_mode):
			continue
		try:
			child = os.open(name, OPEN_DIR, dir_fd=dirFd)
			try:
				below, skipped = usage(child)
			finally:
				os.close(child)
		except OSError as error:
			if error.errno in UNREADABLE:
				unreadable += 1
			elif error.errno not in CHANGED:
				raise
			continue
		total, unreadable = total + below, unreadable + skipped
	return total, unreadable


def measure(path):
	"""usage of the directory at path; OSError when it can't be opened or listed itself."""
	fd = os.open(path, OPEN_DIR)
	try:
		return usage(fd)
	finally:
		os.close(fd)


class Watcher:
	"""The thread that walks a run directory (module doc). reason: why the suite must stop, None while it needn't."""

	def __init__(self, path, maxBytes, interval):
		self.path, self.maxBytes, self.interval = path, maxBytes, interval
		self.peak, self.walks, self.unreadable = 0, 0, 0
		self.reason = None
		self._stop = threading.Event()
		self._ended = False  # True once the loop was left on purpose, with its result in reason
		self._thread = threading.Thread(target=self._watch, daemon=True)

	def start(self):
		self._thread.start()

	def _watch(self):
		try:
			self._walkUntilStopped()
		except BaseException as error:  # whatever it is, an unmeasured suite must not run on
			self.reason = f"the suite's temporary files can't be measured ({type(error).__name__}: {error})"
		self._ended = True

	def _walkUntilStopped(self):
		while True:
			total, unreadable = measure(self.path)
			self.walks += 1
			self.unreadable += unreadable
			self.peak = max(self.peak, total)
			if total > self.maxBytes:
				self.reason = (f"the suite's temporary files take {asMb(total)}, over the limit of {asMb(self.maxBytes)} "
					f"(hooks.{MAX_KEY})")
				return
			if self._stop.wait(self.interval):
				return

	def stopReason(self):
		if self._thread.is_alive():
			return self.reason
		if not self._ended:
			return "the suite's temporary files can't be measured (the watcher's thread ended on its own)"
		return self.reason

	def finish(self):
		"""Stop and join the thread; its stopReason."""
		self._stop.set()
		self._thread.join()
		return self.stopReason()


class Run:
	"""One memory run (module doc): path (its directory, the suite's TMPDIR), lockFd (for the suite to inherit),
	extraKb (the memory the suite ledger holds for the directory: the limit)."""

	def __init__(self, who, path, lockFd, memory):
		self.who, self.path, self.lockFd, self.memory = who, path, lockFd, memory
		self.extraKb = int(memory.maxKb)
		self.watcher = None
		self._closed, self._reason = False, None

	def watch(self):
		self.watcher = Watcher(self.path, self.memory.maxKb * BYTES_PER_KB, self.memory.watchSeconds)
		self.watcher.start()

	def stopReason(self):
		return self.watcher.stopReason()

	def close(self):
		"""Module doc; a second call only returns the first one's answer."""
		if self._closed:
			return self._reason
		self._closed = True
		try:
			if self.watcher is not None:
				self._reason = self.watcher.finish()
				self._report()
		finally:
			try:
				self._remove()
			finally:
				os.close(self.lockFd)
		return self._reason

	def _report(self):
		seen = self.watcher
		sys.stderr.write(f"{self.who}: suite tmp peak {asMb(seen.peak)}, limit {asMb(seen.maxBytes)}, "
			f"{seen.walks} walk(s), {seen.unreadable} unreadable\n")
		if self._reason is not None:
			sys.stderr.write(f"{self.who}: suite tmp: {self._reason}\n")

	def _remove(self):
		try:
			qg_common.endRun(self.path)
		except OSError as error:
			sys.stderr.write(f"{self.who}: removing the run directory failed ({error})\n")
		left = [p for p in (self.path, self.path + qg_common.RUN_LOCK_SUFFIX) if os.path.lexists(p)]
		for path in left:
			sys.stderr.write(f"{self.who}: not removed: {path}\n")
		if not left and self.watcher is not None:
			sys.stderr.write(f"{self.who}: the run directory is removed; memory mode keeps no run's files: rerun with "
				f"hooks.{MODE_KEY} \"{DISK}\" to look at them\n")


def prepare(memory, who):
	"""The Run of memory, None for disk (module doc, 1-5); Refused or OSError."""
	if memory is None:
		return None
	directory = memoryDirectory(memory.directory)
	parent = ownParent(directory)
	sweep(parent, who)
	free = freeBytes(directory)
	limit = memory.maxKb * BYTES_PER_KB
	if free < limit:
		raise Refused(f"hooks.{MAX_KEY}: {directory} has {asMb(free)} free, below the limit of {asMb(limit)}")
	path, lockFd = qg_common.newRunDir(parent)
	return Run(who, path, lockFd, memory)
