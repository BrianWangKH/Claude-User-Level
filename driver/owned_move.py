"""Moves plans/ between a worktree and its hold directory, and deletes only what this module made.

On one filesystem a move is one rename. Across filesystems it copies, and a process killed halfway leaves temporary data.
A name, a suffix or equal content does not prove that such data is ours. The proof is a record in the hold directory,
which no role can write (home.json driver_code_reviewer_plans_hold_root):

- The record appears whole or not at all (an unnamed file, linked into place). It names a random token, and the token is
  written before any temporary path that carries it exists.
- Temporary data lives only in a container directory made for this move, named with the token. Its inode number is recorded
  before anything is put in it. So a container that is not recorded yet is empty, and rmdir is enough for it; it must also
  have the mode it was made with. The device number is not compared: it can change when the machine restarts.
- A container is removed with rmdir, after the one entry put in it: anything else found there stays, and is a stop.
- A tree is deleted only after its other copy was compared with it and the record says so.

Every rename refuses an existing target (RENAME_NOREPLACE), so a path that appears between two steps is not overwritten.
Whatever cannot be proven ours raises Unowned: the path stays as it is, and the message says what to do.
"""

import ctypes
import errno
import json
import os
import re
import secrets
import shutil
import stat

from driver import config, role_guard

AT_FDCWD = -100  # <fcntl.h>
RENAME_NOREPLACE = 1  # <linux/fs.h>
CONTAINER_MODE = 0o1700  # the sticky bit marks a container from the moment mkdir makes it
CONTENT = "plans"  # the one entry of a container
COPY, OLD = "copy", "old"  # the containers: beside the target, beside the source

_libc = ctypes.CDLL(None, use_errno=True)


class Unowned(OSError):
	"""A path is in the way, and nothing proves that this module made it."""

	def __init__(self, path):
		super().__init__(config.driverValue("driver_plans_unowned_path_text").format(path=path))


def renameNew(source, target):
	"""rename, but never onto a path that exists, not even an empty directory."""
	if _libc.renameat2(AT_FDCWD, os.fsencode(source), AT_FDCWD, os.fsencode(target), RENAME_NOREPLACE) == 0:
		return
	code = ctypes.get_errno()
	if code == errno.EEXIST:
		raise Unowned(target)
	raise OSError(code, os.strerror(code), source, None, target)


def raiseError(error):
	raise error


def contentOf(path):
	"""{relative path: (file type, content hash)} of a tree, to tell whether two trees are the same. A symlink is compared as
	itself, never followed."""
	content = {"": identityOf(path)}
	if not isRealDir(path):
		return content
	for directory, names, files in os.walk(path, onerror=raiseError):
		for name in names + files:
			full = os.path.join(directory, name)
			content[os.path.relpath(full, path)] = identityOf(full)
	return content


def identityOf(path):
	return stat.S_IFMT(os.lstat(path).st_mode), role_guard.fileHash(path)


def isRealDir(path):
	return os.path.isdir(path) and not os.path.islink(path)


class Move:
	"""One recorded move of source to target, and its state as the record tells it."""

	def __init__(self, record, token, source, target, events=()):
		self.record, self.token, self.source, self.target = record, token, source, target
		self.made, self.placed, self.verified = {}, None, False
		for event in events:
			self.apply(event)

	def apply(self, event):
		if "made" in event:
			self.made[event["made"]] = event["inode"]
		self.placed = event.get("placed", self.placed)
		self.verified = event.get("verified", self.verified)

	def note(self, **event):
		"""Appends one line to the record, after a newline: a line a kill cut short then stays a line of its own, which
		readMove skips."""
		descriptor = os.open(self.record, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
		try:
			os.write(descriptor, b"\n" + lineOf(event))
		finally:
			os.close(descriptor)
		self.apply(event)

	def container(self, side):
		beside = self.target if side == COPY else self.source
		return f"{beside}{config.driverValue('driver_code_reviewer_plans_aside_suffix')}.{self.token}"

	def content(self, side):
		return os.path.join(self.container(side), CONTENT)

	def make(self, side):
		path = self.container(side)
		try:
			os.mkdir(path, CONTAINER_MODE)
		except FileExistsError as error:
			raise Unowned(path) from error
		self.note(made=side, inode=os.lstat(path).st_ino)

	def owns(self, side):
		"""Whether the path at this side's name is the container this move made. Something this module cannot have made is
		False, and is left alone; Unowned when a container was recorded and another path has its name now."""
		path = self.container(side)
		if not os.path.lexists(path):
			return False
		info = os.lstat(path)
		if side in self.made:
			if stat.S_ISDIR(info.st_mode) and info.st_ino == self.made[side]:
				return True
			raise Unowned(path)
		mode = stat.S_IMODE(info.st_mode) & ~stat.S_ISGID  # a new directory inherits setgid
		return (stat.S_ISDIR(info.st_mode) and mode == CONTAINER_MODE and info.st_uid == os.geteuid()
			and not os.listdir(path))

	def drop(self, side):
		"""Removes a container and the one entry this module put in it."""
		if not self.owns(side):
			return
		inner = self.content(side)
		if side in self.made and os.path.lexists(inner):
			if side == OLD and not self.verified:
				raise Unowned(inner)  # never compared with the target: it may be the only copy
			if isRealDir(inner):
				shutil.rmtree(inner)
			else:
				os.remove(inner)
		try:
			os.rmdir(self.container(side))
		except OSError as error:
			if error.errno in (errno.ENOTEMPTY, errno.EEXIST):
				raise Unowned(self.container(side)) from error
			raise

	def run(self):
		"""The whole move. The target holds a whole tree or nothing, whenever the process dies."""
		self.make(COPY)
		inner = self.content(COPY)
		if isRealDir(self.source):
			shutil.copytree(self.source, inner, symlinks=True)
		else:
			shutil.copy2(self.source, inner, follow_symlinks=False)
		self.note(placed=os.lstat(inner).st_ino)
		renameNew(inner, self.target)
		self.finish()

	def finish(self):
		"""The rest of a move whose target is in place."""
		self.setAside()
		self.close()

	def setAside(self):
		"""Deletes the source once the target is known to hold the same: out of its name first, then compared, then deleted."""
		self.make(OLD)
		renameNew(self.source, self.content(OLD))
		if not self.settleOld():
			self.close()
			raise OSError(config.driverValue("driver_plans_changed_in_move_text").format(source=self.source, target=self.target))

	def settleOld(self):
		"""A source that was set aside: verified against the target, or put back under its name (False)."""
		inner = self.content(OLD)
		if self.verified or OLD not in self.made or not self.owns(OLD) or not os.path.lexists(inner):
			return True
		if not os.path.lexists(self.target) or contentOf(inner) != contentOf(self.target):
			renameNew(inner, self.source)
			return False
		self.note(verified=True)
		return True

	def close(self):
		"""Removes what is left of the move; the record goes last."""
		self.drop(COPY)
		self.drop(OLD)
		os.unlink(self.record)

	def hasTwoCopies(self):
		"""A kill between placing the copy and setting the source aside: both names hold the same, and the record proves that
		the target is the copy this move made."""
		return (self.placed is not None and os.path.lexists(self.source) and os.path.lexists(self.target)
			and os.lstat(self.target).st_ino == self.placed and contentOf(self.source) == contentOf(self.target))


def lineOf(event):
	return (json.dumps(event, sort_keys=True) + "\n").encode("utf-8")


def recordPattern():
	return re.compile(re.escape(config.driverValue("driver_code_reviewer_plans_record_prefix")) + r"([0-9a-f]{32})")


def begin(records, source, target, placed=None):
	"""A new move with its record in the directory records. The record gets its name only when it is complete."""
	token = secrets.token_hex(16)
	record = os.path.join(records, config.driverValue("driver_code_reviewer_plans_record_prefix") + token)
	events = [] if placed is None else [{"placed": placed}]
	directory = os.open(records, os.O_RDONLY | os.O_DIRECTORY)
	try:
		linkRecord(directory, record, b"".join(map(lineOf, [{"token": token, "source": source, "target": target}, *events])))
	finally:
		os.close(directory)
	return Move(record, token, source, target, events)


def linkRecord(directory, record, content):
	descriptor = os.open(os.path.dirname(record), os.O_TMPFILE | os.O_WRONLY, 0o600)
	try:
		os.write(descriptor, content)
		# src_dir_fd: without it os.link would link the /proc entry itself, not the file behind it
		os.link(f"/proc/self/fd/{descriptor}", record, src_dir_fd=directory, follow_symlinks=True)
	finally:
		os.close(descriptor)


def movesIn(records, names):
	"""The unfinished moves between the two names. A file that is not one of our records is not looked at further."""
	if not os.path.isdir(records):
		return []
	moves = []
	for name in sorted(os.listdir(records)):
		match = recordPattern().fullmatch(name)
		path = os.path.join(records, name)
		if match and stat.S_ISREG(os.lstat(path).st_mode):
			move = readMove(path, match.group(1), names)
			if move is not None:
				moves.append(move)
	return moves


def readMove(path, token, names):
	with open(path, "rb") as handle:
		header, *events = map(parsed, handle.read().split(b"\n"))
	if header.get("token") != token or (header.get("source"), header.get("target")) not in (names, names[::-1]):
		return None
	return Move(path, token, header["source"], header["target"], events)


def parsed(line):
	"""A record line's object; {} for an empty or a cut line."""
	try:
		value = json.loads(line)
	except ValueError:
		return {}
	return value if isinstance(value, dict) else {}


def move(source, target, records):
	"""Moves source to target, which must not exist. records: the hold directory."""
	try:
		renameNew(source, target)
	except OSError as error:
		if error.errno != errno.EXDEV:
			raise
		begin(records, source, target).run()


def settle(plans, held, records):
	"""Finishes or undoes every move a killed process left between plans and held. When both names hold the same tree and a
	record proves the copy, held is the one that goes. Two different trees are left as they are."""
	for one in movesIn(records, (plans, held)):
		one.settleOld()
		if one.hasTwoCopies():
			begin(records, held, plans, placed=os.lstat(plans).st_ino).finish()
		one.close()
