"""The client a sandboxed role runs to have the driver run tests for it (driver/test_broker.py copies it into the role's
request directory, with settings.json beside it).

Usage: python3 <client> [--language NAME] [TEST ...]  (TEST: a path or pytest node id relative to the worktree; none runs
the whole suite). It writes <id>.request.json beside itself, waits for <id>.result.json, prints the result's tail and
where the whole output is, and exits 0 when the tests passed, 1 when they failed, 2 on an error or when no answer came in
time. Standard library only: it runs with the role's python3, inside the role's sandbox.
"""

import json
import os
import secrets
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
EXIT_PASSED, EXIT_FAILED, EXIT_ERROR = 0, 1, 2


def settings():
	with open(os.path.join(HERE, "settings.json"), encoding="utf-8") as handle:
		return json.load(handle)


def requestOf(argv):
	"""The request for argv: {"tests": [...]} plus "language" when --language NAME comes first."""
	if argv[:1] == ["--language"]:
		if len(argv) < 2:
			raise SystemExit("run-tests: --language needs a name")
		return {"language": argv[1], "tests": argv[2:]}
	return {"tests": argv}


def send(ident, request):
	"""Writes the request whole before it can be seen (a temporary name, then a rename)."""
	temporary = os.path.join(HERE, f".{ident}.request.tmp")
	with open(temporary, "w", encoding="utf-8") as handle:
		json.dump(request, handle)
	os.replace(temporary, os.path.join(HERE, f"{ident}.request.json"))


def answerOf(ident, pollSeconds, waitMaxSeconds):
	"""The driver's answer, or None when none came within waitMaxSeconds."""
	path = os.path.join(HERE, f"{ident}.result.json")
	deadline = time.monotonic() + waitMaxSeconds
	while time.monotonic() < deadline:
		try:
			with open(path, encoding="utf-8") as handle:
				return json.load(handle)
		except FileNotFoundError:
			time.sleep(pollSeconds)
	return None


def main(argv):
	values = settings()
	ident = secrets.token_hex(8)
	send(ident, requestOf(argv))
	answer = answerOf(ident, values["poll_seconds"], values["wait_max_seconds"])
	if answer is None:
		print(f"run-tests: no answer from the driver within {values['wait_max_seconds']} seconds")
		return EXIT_ERROR
	status = answer.get("status")
	if status == "error":
		print(f"run-tests: error: {answer.get('message', '')}")
		return EXIT_ERROR
	print(answer.get("tail", ""))
	print(f"run-tests: {status} ({answer.get('outcome', '')}); whole output: {answer.get('output_file', '')}")
	return {"passed": EXIT_PASSED, "failed": EXIT_FAILED}.get(status, EXIT_ERROR)


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
