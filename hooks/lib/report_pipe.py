"""A pipe on which a program that the gates start reports about its run, apart from the output: the cgroup shim's
(cgroup_guard.Channel) and bwrap's (qg_common.BwrapStatus). The write end goes to the program (passFds); the read end is read
here and never blocks, so a report that is missing or cut off is seen as such and nothing waits for it.
Stdlib only. Fails: OSError when no pipe can be made.
"""
import os

READ_BYTES = 4096


class ReportPipe:
	"""The pipe of one run. The write end is closed here once the program has started (closeWrite)."""

	def __init__(self):
		self.readFd, self.writeFd = os.pipe()
		os.set_blocking(self.readFd, False)
		self.passFds = (self.writeFd,)
		self._text = b""
		self._closed = set()

	def _close(self, fd):
		if fd not in self._closed:
			self._closed.add(fd)
			os.close(fd)

	def closeWrite(self):
		self._close(self.writeFd)

	def close(self):
		self.closeWrite()
		self._close(self.readFd)

	def lines(self):
		"""Everything the program has written so far, as lines."""
		while self.readFd not in self._closed:
			try:
				chunk = os.read(self.readFd, READ_BYTES)
			except BlockingIOError:
				break
			if not chunk:
				break
			self._text += chunk
		return self._text.decode("utf-8", "replace").splitlines()
