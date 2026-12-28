"""A total wall-clock budget and a bounded call. The clock is read at call time, so a test may
replace time.monotonic."""

import threading
import time


class Deadline:
	def __init__(self, seconds):
		self._end = time.monotonic() + seconds

	def remaining(self):
		return self._end - time.monotonic()

	def expired(self):
		return time.monotonic() >= self._end


def runBounded(work, deadline):
	"""Runs `work()` in a worker thread and waits for it until the deadline. Raises TimeoutError when it is still
	running (or the deadline has passed); the worker is then abandoned, and the caller
	must stop whatever it blocks on. Exceptions
	from `work` are re-raised in the caller's thread."""
	outcome = {}

	def target():
		try:
			outcome["value"] = work()
		except BaseException as error:  # handed to the caller's thread below
			outcome["error"] = error

	worker = threading.Thread(target=target, daemon=True)
	worker.start()
	worker.join(max(deadline.remaining(), 0))
	if worker.is_alive() or deadline.expired():
		raise TimeoutError("deadline passed")
	if "error" in outcome:
		raise outcome["error"]
	return outcome["value"]
