"""The machine-wide ledger of the memory and the CPUs of the test suites running at the same time, so several can
run in parallel without together taking more memory than the machine has (each one counting only MemAvailable at
its own start would let two suites each take half of the same memory) or more
workers than it has CPUs (each suite taking every core, two suites would start twice the cores).

reserve(wanted) is a context manager that grants a worker count and holds it while the suite runs:
- the grant, under the ledger's lock: fit = min(wanted, what memory allows, the share of the free CPUs).
  Memory (grantFor): min(MemTotal x share - reserved, MemAvailable x share) // workerKb; share = home.json hooks
  suite_memory_share_factor, workerKb = suite_worker_memory_kb, reserved = the KB the live reservations hold. The
  MemAvailable term keeps what other programs use now out of the grant.
  CPU: free = cpus - the workers the live reservations hold, never below 0 (cpuFree); cpus is passed in, in
  production the CPUs this process may use (cpuCount). While a CPU is free one newly granted suite takes at most
  max(1, floor(free x suite_cpu_share_factor)) (cpuGrant), so a suite that starts next still finds CPUs instead of
  waiting behind the first; with none free nothing fits. On 12 CPUs at 0.5, suites starting one after another get
  6, 3, 1, 1, 1 and the next one waits: the grants never add up to more than the CPUs.
- fit >= 1: a reservation of fit workers (fit x workerKb) is written and held. fit < 1: the ledger is read again every
  suite_ledger_poll_seconds, up to suite_ledger_wait_max_seconds; then one worker is granted anyway (a suite that never
  starts would stop the flow) and waited is set on the reservation's result, for the caller to say so.
- one file per reservation in the ledger directory (suite_ledger_dir, {uid} the user id), created and locked under
  the ledger's lock and held under an exclusive flock for the suite's life, removed when it ends. A reservation file
  whose lock can be taken belongs to a process that ended without removing it (killed, crashed): it is dropped. A
  flock is the kernel's, so this holds across sandboxes and pid namespaces, unlike a recorded pid.
reserveAll(n) holds exactly n (a command with a fixed -n n, the person's own count): it waits, bounded as reserve
does, until all n fit in memory and n <= the free CPUs (not their share: -n auto starts at once on an idle machine),
then holds n; after the wait it holds n anyway (waited is set).
reserve(extraKb=...) holds memory besides the workers' (run-suite.py's memory mode: the limit of the suite's temporary
files in memory): extraKb is taken off what memory allows before any worker is granted (min(MemTotal x share -
reserved, MemAvailable x share) - extraKb), and the reservation's kb is workers x workerKb + extraKb, so every reader
of kb counts it. With extraKb above 0, a wait that ends without room refuses (NoRoom) instead of granting one worker.
reserveAll(n, cpus=cap, memoryWorkers=N) (a fixed -n N under a cgroup containment): the CPU
side is n = min(N, cap) workers against the cap's CPUs, the memory side the N workers' (the reservation's kb).
hold(workers) holds a count already chosen (a suite started with a given -n): counted by every later grant, in
memory and in CPUs, never waited for or cut.
Who holds what (whoever starts a suite holds its workers): hooks/tools/run-suite.py (the hook suite's launcher,
suite_command.reservedWorkers: a grant), every gate command (qg_common.workerGrant, called by crap-gate, mutation
and auto-merge: {workers} is a grant, a fixed -n N / -n auto is reserveAll, no -n or -n 0 is one process left to
qg_common.runCommand's heldOrWarned; auto-merge's never waits, under the merge lock), the test configuration (not included in the public version; the
backstop for a suite started any other way: the -n it was given, heldOrWarned-like). suite_command.suiteWorkers (suite-workers.py) only reads it.
A grant (reserve, reserveAll) fails closed (no guessed count); a hold for a backstop fails open with a warning (it must never stop a run).
A grant given a cancel event (a threading.Event: a parallel caller stopping, mutation.py's pool) raises Cancelled instead of
waiting on once the event is set: checked before each read of the ledger, and the poll's sleep is a wait on the event, so
a cancel during the wait returns at once, never after the wait's end; nothing is reserved then. Without one, it waits as usual.
Reads: /proc/meminfo, the CPUs this process may use, the ledger directory. Writes: the ledger directory.
Fails: closed for a grant: a meminfo or a setting that can't be used raises (ValueError, OSError, a settings error),
never a guessed count; a live reservation file that can't be read counts one worker and its memory, and one without
a usable worker count its memory's worth of workers (kb // workerKb, at least 1), never none; a reservation file
counts for nothing only after its lock was taken.
"""

import contextlib
import fcntl
import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
from memory_fit import MEMINFO, memAvailableKb  # noqa: E402

LOCK_NAME = "ledger.lock"


class NoRoom(ValueError):
	"""A reservation with extraKb found no room before the wait was over (module doc): nothing is held."""


class Cancelled(Exception):
	"""The caller's cancel event was set (module doc): the grant or run it guarded was given up, nothing is held. Never
	a result: a cancelled run is no exit code, no timeout and no catch."""


def cancelKwargs(cancel):
	"""{"cancel": cancel} for a call that takes one, {} without: a call without a cancel event waits as usual."""
	return {} if cancel is None else {"cancel": cancel}


def raiseIfCancelled(cancel, what):
	if cancel is not None and cancel.is_set():
		raise Cancelled(f"{what}: cancelled")
SUFFIX = ".json"
MEM_TOTAL = "MemTotal:"


def memTotalKb(meminfoText):
	"""MemTotal in kB from the text of /proc/meminfo; ValueError when the line is missing or malformed."""
	for line in meminfoText.splitlines():
		if line.startswith(MEM_TOTAL):
			fields = line[len(MEM_TOTAL):].split()
			if len(fields) == 2 and fields[1] == "kB" and fields[0].isdigit():
				return int(fields[0])
			raise ValueError(f"malformed line {line!r}")
	raise ValueError(f"no {MEM_TOTAL} line")


def settings():
	"""The ledger's settings from home.json hooks (module doc), checked: ValueError naming a bad key."""
	values = homeconfig.load("hooks")
	share = values["suite_memory_share_factor"]
	if not 0 < share <= 1:
		raise ValueError(f"suite_memory_share_factor must be in (0, 1], got {share}")
	cpuShare = values["suite_cpu_share_factor"]
	if isinstance(cpuShare, bool) or not isinstance(cpuShare, (int, float)) or not 0 < cpuShare <= 1:
		raise ValueError(f"suite_cpu_share_factor must be a number in (0, 1], got {cpuShare!r}")
	if values["suite_worker_memory_kb"] <= 0:
		raise ValueError(f"suite_worker_memory_kb must be positive, got {values['suite_worker_memory_kb']}")
	if not values["suite_ledger_poll_seconds"] > 0:
		raise ValueError(f"suite_ledger_poll_seconds must be positive, got {values['suite_ledger_poll_seconds']}")
	if not values["suite_ledger_wait_max_seconds"] >= 0:
		raise ValueError(f"suite_ledger_wait_max_seconds must be 0 or more, got {values['suite_ledger_wait_max_seconds']}")
	return {"share": share, "cpu_share": cpuShare, "worker_kb": values["suite_worker_memory_kb"],
		"poll_seconds": values["suite_ledger_poll_seconds"], "wait_max_seconds": values["suite_ledger_wait_max_seconds"],
		"dir": values["suite_ledger_dir"].format(uid=os.getuid())}


def ledgerDir():
	"""The configured ledger directory (suite_ledger_dir)."""
	return settings()["dir"]


def grantFor(wanted, totalKb, availableKb, reservedKb, share, workerKb, extraKb=0):
	"""The workers that fit in memory next to extraKb (module doc), capped at wanted; 0 when not even one does."""
	room = min(totalKb * share - reservedKb, availableKb * share) - extraKb
	return max(0, min(wanted, int(room // workerKb)))


def cpuCount():
	"""The CPUs this process may use: the count a grant budgets from when it is given none (tests give or replace it)."""
	return len(os.sched_getaffinity(0))


def cpuFree(cpus, heldWorkers):
	"""The CPUs no live reservation's worker holds; 0 when the workers held are as many as the CPUs or more."""
	return max(0, cpus - heldWorkers)


def cpuGrant(free, share):
	"""The most workers one newly granted suite may take of free CPUs (module doc): floor(free x share), at least 1
	while a CPU is free; 0 with none."""
	return max(1, int(free * share)) if free >= 1 else 0


def heldBy(path, workerKb):
	"""(KB, workers) a live (locked) reservation file records. One whose KB can't be read counts one worker and its
	memory (workerKb, 1). A worker count that is missing or not a whole number of 1 or more is worked out from the
	KB: kb // workerKb, at least 1: a live reservation never counts
	for no worker."""
	try:
		with open(path, encoding="utf-8") as f:
			data = json.load(f)
		kb = int(data["kb"])
	except (OSError, ValueError, KeyError, TypeError):
		return workerKb, 1
	workers = data.get("workers")
	usable = isinstance(workers, int) and not isinstance(workers, bool) and workers >= 1
	return kb, workers if usable else max(1, kb // workerKb)


def liveHeld(directory, workerKb):
	"""(KB, workers) the live reservations in directory hold; a reservation whose lock is free is removed (module
	doc); a live one that can't be read counts one worker and workerKb (heldBy), so a damaged file never frees
	memory or a CPU. Called under the ledger's lock."""
	totalKb, totalWorkers = 0, 0
	for name in os.listdir(directory):
		if not name.endswith(SUFFIX):
			continue
		path = os.path.join(directory, name)
		try:
			fd = os.open(path, os.O_RDONLY)
		except FileNotFoundError:
			continue
		try:
			fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
		except BlockingIOError:
			kb, workers = heldBy(path, workerKb)
			totalKb, totalWorkers = totalKb + kb, totalWorkers + workers
			os.close(fd)
			continue
		try:
			os.unlink(path)  # its owner is gone
		except OSError:
			pass
		finally:
			os.close(fd)
	return totalKb, totalWorkers


def liveReservedKb(directory, workerKb):
	"""The KB of liveHeld (which also drops the reservations whose owner ended). Called under the ledger's lock."""
	return liveHeld(directory, workerKb)[0]


def fitNow(wanted, allOfIt, meminfoKb, directory, values, cpus, extraKb=0):
	"""The workers of wanted that fit now in memory and in the CPUs (module doc); 0 when not even one does. allOfIt
	(reserveAll): every free CPU may be taken; else (a grant) only their share. meminfoKb is readMeminfo's (total,
	available); cpus None is cpuCount(). Called under the ledger's lock."""
	reservedKb, heldWorkers = liveHeld(directory, values["worker_kb"])
	memoryFit = grantFor(wanted, *meminfoKb, reservedKb, values["share"], values["worker_kb"], extraKb)
	free = cpuFree(cpuCount() if cpus is None else cpus, heldWorkers)
	return min(memoryFit, free if allOfIt else cpuGrant(free, values["cpu_share"]))


@contextlib.contextmanager
def ledgerLock(directory):
	os.makedirs(directory, exist_ok=True)
	fd = os.open(os.path.join(directory, LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
	try:
		fcntl.flock(fd, fcntl.LOCK_EX)
		yield
	finally:
		os.close(fd)


def readMeminfo(meminfo):
	with open(meminfo, encoding="utf-8") as f:
		text = f.read()
	return memTotalKb(text), memAvailableKb(text)


def peek(wanted, meminfo=MEMINFO, directory=None, values=None, cpus=None):
	"""The workers a reservation would be granted now (no reservation written, no wait): suite-workers.py's count.
	At least 1. cpus: the CPU count the free CPUs are worked out from (None: cpuCount())."""
	values = values or settings()
	directory = directory or values["dir"]
	meminfoKb = readMeminfo(meminfo)
	with ledgerLock(directory):
		return max(1, fitNow(wanted, False, meminfoKb, directory, values, cpus))


class Reservation:
	"""A granted reservation: workers, waited (True when it was granted although not even one fit, after the wait),
	fd (the reservation file's locked descriptor: a launcher passes it to the suite it starts, so the lock, and with it
	the reservation, lives as long as the suite does even when the launcher is killed)."""

	def __init__(self, workers, waited, fd=None):
		self.workers = workers
		self.waited = waited
		self.fd = fd


def writeReservation(directory, workers, workerKb, extraKb=0):
	"""(path, fd) of a new reservation of workers (and extraKb of memory besides), created and flocked (call under the
	ledger's lock)."""
	path = os.path.join(directory, f"{os.getpid()}-{uuid.uuid4().hex}{SUFFIX}")
	fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
	try:
		fcntl.flock(fd, fcntl.LOCK_EX)
		data = json.dumps({"kb": workers * workerKb + extraKb, "workers": workers, "pid": os.getpid()}).encode()
		if os.write(fd, data) != len(data):
			raise OSError(f"short write of {path}")
	except BaseException:
		release(path, fd)  # never leave an empty reservation behind (a full disk)
		raise
	return path, fd


def release(path, fd):
	try:
		os.unlink(path)
	except OSError:
		pass
	os.close(fd)


def claim(wanted, allOfIt, meminfo, directory, values, clock, sleep, waitMaxSeconds, cancel=None, cpus=None,
		extraKb=0, memoryWorkers=None):
	"""(workers, waited, path, fd) of a new reservation, under the ledger's lock, read again every poll_seconds until it
	fits or the wait is over. allOfIt: it fits only when all of wanted does (reserveAll); else when one worker does and
	the grant is what fits, capped at wanted (reserve). When the wait is over without a fit the reservation is made
	anyway (waited): one worker, or all of wanted. cancel (module doc): Cancelled before any read once it is set; the
	poll waits on it instead of sleeping. cpus as fitNow. extraKb (module doc): above 0, NoRoom instead of that.
	memoryWorkers (reserveAll): the workers whose memory is held, at least wanted (the CPU count): the memory of the
	ones beyond wanted is held and needed besides, and never makes the wait end in NoRoom."""
	heldKb = extraKb + (0 if memoryWorkers is None else (memoryWorkers - wanted) * values["worker_kb"])
	deadline = clock() + (values["wait_max_seconds"] if waitMaxSeconds is None else waitMaxSeconds)
	while True:
		raiseIfCancelled(cancel, "suite ledger grant")
		meminfoKb = readMeminfo(meminfo)
		with ledgerLock(directory):
			fit = fitNow(wanted, allOfIt, meminfoKb, directory, values, cpus, heldKb)
			fits = fit >= (wanted if allOfIt else 1)
			waited = not fits and clock() >= deadline
			if waited and extraKb > 0:
				raise NoRoom(f"no worker fits next to {extraKb} KB held besides the workers (the suite's temporary files "
					"in memory) and the suites running now, after the wait")
			if fits or waited:
				workers = wanted if allOfIt else max(1, fit)
				path, fd = writeReservation(directory, workers, values["worker_kb"], heldKb)
				return workers, waited, path, fd
		if cancel is None:
			sleep(values["poll_seconds"])
		else:
			cancel.wait(values["poll_seconds"])


@contextlib.contextmanager
def reserve(wanted, meminfo=MEMINFO, directory=None, values=None, clock=time.monotonic, sleep=time.sleep,
		waitMaxSeconds=None, cancel=None, cpus=None, extraKb=0):
	"""Grant and hold a worker count while the block runs (module doc); yields a Reservation. waitMaxSeconds
	replaces suite_ledger_wait_max_seconds (0: never wait, e.g. under another lock); cancel as claim; cpus: the CPU
	count the free CPUs are worked out from (None: cpuCount()); extraKb: memory held besides the workers' (module
	doc; NoRoom)."""
	values = values or settings()
	workers, waited, path, fd = claim(wanted, False, meminfo, directory or values["dir"], values, clock, sleep, waitMaxSeconds,
		cancel, cpus, extraKb)
	try:
		yield Reservation(workers, waited, fd)
	finally:
		release(path, fd)


@contextlib.contextmanager
def reserveAll(n, meminfo=MEMINFO, directory=None, values=None, clock=time.monotonic, sleep=time.sleep,
		waitMaxSeconds=None, cancel=None, cpus=None, memoryWorkers=None):
	"""Hold exactly n workers while the block runs, for a command that starts n processes whatever the ledger says (a
	fixed -n n): waits, as reserve does, until all n fit in memory and in the free CPUs (reserve is content with
	fewer, and takes only a share of them), then holds n; when the wait is over without room it holds n anyway and waited is set (never worse than a
	hold, which never waits). ValueError for n below 1; meminfo and setting errors as reserve; cancel and cpus as
	reserve. memoryWorkers (default n): n is the CPU side of the request and the reservation's workers; the memory
	of memoryWorkers workers is needed and held (a fixed -n N under the CPU cap of a cgroup containment: n = min(N,
	cap), memoryWorkers = N; ValueError below n)."""
	if n < 1:
		raise ValueError(f"reserveAll needs a worker count of 1 or more, got {n}")
	if memoryWorkers is not None and memoryWorkers < n:
		raise ValueError(f"reserveAll: memoryWorkers {memoryWorkers} is below the worker count {n}")
	values = values or settings()
	workers, waited, path, fd = claim(n, True, meminfo, directory or values["dir"], values, clock, sleep, waitMaxSeconds,
		cancel, cpus, memoryWorkers=memoryWorkers)
	try:
		yield Reservation(workers, waited, fd)
	finally:
		release(path, fd)


@contextlib.contextmanager
def heldOrWarned(workers, who):
	"""hold(workers) for the block, failing open: a ledger that can't be used (settings, directory) prints a warning
	to stderr naming who and the block runs without a reservation; workers 0 holds nothing (the caller holds them).
	For the backstops (a gate's sandboxed command, a suite started without the launcher); a grant fails closed."""
	if workers <= 0:
		yield None
		return
	manager = hold(workers)
	try:
		reservation = manager.__enter__()
	except (OSError, ValueError, KeyError, TypeError, homeconfig.ConfigError) as error:
		sys.stderr.write(f"{who}: the suite ledger can't be used ({error}); running without a reservation\n")
		yield None
		return
	try:
		yield reservation
	finally:
		manager.__exit__(None, None, None)


@contextlib.contextmanager
def hold(workers, directory=None, values=None):
	"""Hold a reservation of a worker count already chosen (a suite started with a given -n): counted by every
	grant while the block runs, in memory and in CPUs, never waited for or cut."""
	values = values or settings()
	directory = directory or values["dir"]
	with ledgerLock(directory):
		liveReservedKb(directory, values["worker_kb"])  # drops what ended without removing its file
		path, fd = writeReservation(directory, workers, values["worker_kb"])
	try:
		yield Reservation(workers, False, fd)
	finally:
		release(path, fd)
