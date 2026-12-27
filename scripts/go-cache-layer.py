#!/usr/bin/env python3
"""A Go build cache in two layers: the shared cache is only read, everything new goes to the private one ($GOCACHE).

Go starts it as GOCACHEPROG (home.json gate_sandbox env_set for the gates, driver/role_limits.py for a role,
scripts/repo-check.py for a session) and talks JSON lines with it on stdin and stdout; the protocol is the Go source's
cmd/go/internal/cacheprog. A sandboxed process may not write the person's build cache: an entry it planted there would be
linked into the next build of another topic or of the person. Go does not work with a read-only GOCACHE (a build that has to
store something fails), so new entries go to the private directory and the shared one still answers for what the person built.

Usage: go-cache-layer.py <shared cache directory>   (GOCACHE names the private one)

Both directories have Go's own layout, <xx>/<action id>-a (one line: v1, action id, output id, size, time) and
<xx>/<output id>-d, so the private one is an ordinary cache for a go command without GOCACHEPROG.
Reads: both directories. Writes: the private one. Fails: an unreadable or malformed entry is a miss; a put that cannot be
stored is an error answer, which Go reports.
"""

import base64
import json
import os
import re
import sys
import tempfile
import time
from datetime import UTC, datetime

ENTRY = re.compile(r"v1 ([0-9a-f]{64}) ([0-9a-f]{64}) +(\d+) +(\d+)\n")
NANOSECONDS = 1_000_000_000


def pathOf(root, name, kind):
	return os.path.join(root, name[:2], f"{name}-{kind}")


def lookUp(root, action):
	"""(output id, size, time in nanoseconds, path) of the entry for action in the cache at root, or None."""
	try:
		with open(pathOf(root, action, "a"), encoding="ascii") as entry:
			found = ENTRY.fullmatch(entry.read())
		if found is None or found.group(1) != action:
			return None
		output, size = found.group(2), int(found.group(3))
		path = pathOf(root, output, "d")
		return (output, size, int(found.group(4)), path) if os.path.getsize(path) == size else None
	except (OSError, ValueError):
		return None


def writeWhole(path, data):
	"""path with data, never seen half written: a parallel go command may share the private cache."""
	os.makedirs(os.path.dirname(path), exist_ok=True)
	handle, pending = tempfile.mkstemp(dir=os.path.dirname(path))
	with os.fdopen(handle, "wb") as out:
		out.write(data)
	os.replace(pending, path)


def get(layers, request):
	action = base64.b64decode(request["ActionID"]).hex()
	for root in layers:
		found = lookUp(root, action)
		if found:
			output, size, stored, path = found
			when = datetime.fromtimestamp(stored // NANOSECONDS, UTC).isoformat()
			return {"OutputID": base64.b64encode(bytes.fromhex(output)).decode(), "Size": size, "Time": when, "DiskPath": path}
	return {"Miss": True}


def put(private, request, body):
	action, output = (base64.b64decode(request[name]).hex() for name in ("ActionID", "OutputID"))
	path = pathOf(private, output, "d")
	writeWhole(path, body)
	writeWhole(pathOf(private, action, "a"), f"v1 {action} {output} {len(body):20d} {time.time_ns():20d}\n".encode())
	return {"DiskPath": path}


def answer(layers, request, readLine):
	"""The answer to one request; readLine gives the body line that follows a put with a size."""
	if request["Command"] == "get":
		return get(layers, request)
	if request["Command"] == "put":
		body = base64.b64decode(json.loads(readLine())) if request.get("BodySize") else b""
		return put(layers[0], request, body)
	return {}


def nextLine(stream):
	"""The next line that is not empty, or "" at the end (Go separates a body from the next request by blank lines)."""
	for line in stream:
		if line.strip():
			return line
	return ""


def main(argv):
	private = os.environ.get("GOCACHE", "")
	if len(argv) != 2 or not os.path.isabs(private):
		sys.stderr.write("usage: GOCACHE=<absolute private directory> go-cache-layer.py <shared cache directory>\n")
		return 2
	layers = (private, os.path.abspath(argv[1]))

	def send(message):
		print(json.dumps(message), flush=True)

	send({"ID": 0, "KnownCommands": ["get", "put", "close"]})
	while line := nextLine(sys.stdin):
		request = json.loads(line)
		try:
			found = answer(layers, request, lambda: nextLine(sys.stdin))
		except OSError as error:
			found = {"Err": f"go-cache-layer: {error}"}
		send({"ID": request["ID"], **found})
		if request["Command"] == "close":
			break
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv))
