"""The merge queue of one main checkout. A local-mode run whose work is ready for the merge stage registers here; only the head
(the first entry) runs the merge stage (merge-main, the post-merge gates and reviewer, the local merge); the others wait.

The queue is one JSON file under the main checkout's common git dir (driver_merge_queue_dir_name), next to the thread markers.
Every read and write holds an exclusive flock on the lock file, and the file is replaced atomically, so the run processes
(which the role processes cannot write) update it safely. An entry is {"run", "topic", "pid", "start"} in queue order. An entry
whose process is gone is removed by the next operation (isAlive is injected; the default compares the pid's start time as
run_control does). A waiting run polls its place with the injected sleep.

Operations: register (a run joins at the end; a run already queued keeps its place), leave (removed), standing (its place and
the queue length, for status), promote (a topic moved behind the head: the head keeps its turn), waitForTurn (register, then poll
until the run is the head).
"""

import contextlib
import fcntl
import os
import time

from driver import config, git, run_control

HEAD = 1  # the 1-based place of the run that merges
HEAD_INDEX = 0  # the same place as a list index


class QueueError(Exception):
	"""A promote of a topic that is not in the queue."""


def entryIsAlive(entry):
	"""True when the entry's process is alive and still the process it was registered by (same pid, same start time)."""
	start = run_control.startTimeOf(entry["pid"])
	return start is not None and start == entry.get("start")


class MergeQueue:
	def __init__(self, directory, sleep=time.sleep, poll=None, isAlive=None):
		self.directory = directory
		self.path = os.path.join(directory, config.driverValue("driver_merge_queue_file_name"))
		self.lockPath = os.path.join(directory, config.driverValue("driver_merge_queue_lock_file_name"))
		self.sleep = sleep
		self.poll = config.driverValue("driver_merge_queue_poll_seconds") if poll is None else poll
		self.isAlive = isAlive or entryIsAlive

	@contextlib.contextmanager
	def locked(self):
		os.makedirs(self.directory, exist_ok=True)
		with open(self.lockPath, "a", encoding="utf-8") as handle:
			fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
			try:
				yield
			finally:
				fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

	def load(self):
		return run_control.readJson(self.path) or []

	def mutate(self, change):
		"""Runs change(entries) under the lock, on the entries that are alive (dead holders are dropped); the file is written
		only when its entries changed. Returns change's result."""
		with self.locked():
			loaded = self.load()
			entries = [entry for entry in loaded if self.isAlive(entry)]
			result = change(entries)
			if entries != loaded:
				run_control.writeJson(self.path, entries)
			return result

	def register(self, run, topic):
		"""Queues the run at the end (a run already queued keeps its place). Returns its 1-based place."""
		def change(entries):
			if not any(entry["run"] == run for entry in entries):
				pid = os.getpid()
				entries.append({"run": run, "topic": topic, "pid": pid, "start": run_control.startTimeOf(pid)})
			return placeOf(entries, run)

		return self.mutate(change)

	def leave(self, run):
		"""Removes the run from the queue (a run not queued is left as it is, and no file is written)."""
		def change(entries):
			entries[:] = [entry for entry in entries if entry["run"] != run]

		self.mutate(change)

	def standing(self, run):
		"""{"position": 1-based place, "length": entries} of a queued run, or None when the run is not queued."""
		def change(entries):
			index = indexOf(entries, run)
			return None if index is None else {"position": index + 1, "length": len(entries)}

		return self.mutate(change)

	def promote(self, topic):
		"""Moves the topic to the front of the waiting runs: right behind the head, which is merging and finishes first. A topic
		already at the head or right behind it is not moved. Returns the topic's new 1-based place."""
		def change(entries):
			index = next((i for i, entry in enumerate(entries) if entry["topic"] == topic), None)
			if index is None:
				raise QueueError(f"topic {topic} is not in the merge queue")
			run = entries[index]["run"]
			if index > HEAD_INDEX + 1:  # 0 is the head, 1 the one right behind it: both stay
				entries.insert(HEAD_INDEX + 1, entries.pop(index))
			return placeOf(entries, run)

		return self.mutate(change)

	def waitForTurn(self, run, topic):
		"""Queues the run and polls until it is the head. The run is queued again (at the end) if it was dropped meanwhile."""
		while self.register(run, topic) != HEAD:
			self.sleep(self.poll)


def indexOf(entries, run):
	return next((i for i, entry in enumerate(entries) if entry["run"] == run), None)


def placeOf(entries, run):
	index = indexOf(entries, run)
	return None if index is None else index + 1


def queueAt(commonDir):
	"""The queue of the main checkout whose common git dir is commonDir."""
	return MergeQueue(os.path.join(commonDir, config.driverValue("driver_merge_queue_dir_name")))


def queueOfMain(mainDir):
	"""The queue of the main checkout at mainDir (its common git dir; a worktree shares it)."""
	return queueAt(git.gitDirs(mainDir)[1])
