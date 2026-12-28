"""The analysis step of driver.issue_gateway. Runs only inside its sandbox (driver/issue_sandbox.py): bubblewrap with no
network and no mounts but /usr and the two files of the analysis, the gate's seccomp filter, and Landlock.

Input: stdin holds one JSON object {"title", "body"}, then EOF. Channel: the descriptor number is the last argument, an
inherited socket. The program sends one line to ask for the inference request; the host builds that request itself,
sends the reply bytes, and ends the channel. An empty reply means the request failed. Output: stdout holds the
text of the
model's content (choices[0].message.content) and the exit status is 0 only then. The host validates that text again.

Exit 6: the reply holds no such text, or text that isn't valid UTF-8 (a lone surrogate).
Exit 3 / 4: the seccomp filter / Landlock is missing (the host checks these first; this is the check inside the
sandbox).
Standard library only; loaded with `python3 -I`, so the directory of this file is put on the path explicitly.
"""

import json
import os
import pathlib
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # landlock_rules.py is mounted next to this file

EXIT_NO_SECCOMP = 3
EXIT_NO_LANDLOCK = 4
EXIT_BAD_INPUT = 5
EXIT_NO_CONTENT = 6
WRITABLE = []
READABLE = ["/usr", "/proc", "/dev", os.path.dirname(os.path.abspath(__file__))]
INPUT_FIELDS = ("title", "body")


def sandboxProblem():
	"""The exit status of the missing part, or None once the seccomp filter and Landlock are in place."""
	status = pathlib.Path("/proc/self/status").read_text(encoding="ascii")
	if "Seccomp:\t2" not in status.splitlines():
		return EXIT_NO_SECCOMP
	import landlock_rules  # noqa: PLC0415 - after the path is set, the rules module is the one mounted beside this file

	if landlock_rules.abiVersion() < landlock_rules.MIN_ABI:
		return EXIT_NO_LANDLOCK
	landlock_rules.restrictProcess(WRITABLE, READABLE)
	return None


def readInput():
	job = json.loads(sys.stdin.read())
	if not isinstance(job, dict) or set(job) != set(INPUT_FIELDS):
		return None
	if not all(isinstance(job[k], str) for k in INPUT_FIELDS):
		return None
	return job


def noDuplicateKeys(pairs):
	keys = [key for key, _ in pairs]
	if len(keys) != len(set(keys)):
		raise ValueError("duplicate key")
	return dict(pairs)


def replyContent(data):
	"""choices[0].message.content of the reply bytes, or None when the reply has no such text."""
	try:
		reply = json.loads(data.decode("utf-8"), object_pairs_hook=noDuplicateKeys)
		content = reply["choices"][0]["message"]["content"]
	except (ValueError, RecursionError, KeyError, IndexError, TypeError):
		return None
	return content if isinstance(content, str) else None


def askForReply(channelFd):
	"""Asks once over the channel and reads the host's reply to EOF."""
	with socket.socket(fileno=channelFd) as channel:
		channel.sendall(b"ask\n")
		chunks = []
		while chunk := channel.recv(65536):
			chunks.append(chunk)
	return b"".join(chunks)


def main():
	problem = sandboxProblem()
	if problem:
		return problem
	job = readInput()
	if job is None:
		return EXIT_BAD_INPUT
	content = replyContent(askForReply(int(sys.argv[-1])))
	if content is None:
		return EXIT_NO_CONTENT
	try:
		encoded = content.encode("utf-8")
	except UnicodeEncodeError:
		return EXIT_NO_CONTENT
	sys.stdout.buffer.write(encoded)
	sys.stdout.flush()
	return 0


if __name__ == "__main__":
	sys.exit(main())
