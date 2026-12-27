"""Runs only inside bubblewrap, which has already loaded the seccomp filter (opencode_sandbox.filteredBwrap). Applies Landlock
before starting any CLI code."""

import http.server
import json
import pathlib
import socket
import subprocess
import sys
import threading


class Bridge(http.server.BaseHTTPRequestHandler):
	def do_POST(self):
		length = int(self.headers.get("Content-Length", "0"))
		if self.path != "/v1/chat/completions" or not 0 < length <= 16 * 1024 * 1024:
			self.send_error(400)
			return
		with socket.socket(socket.AF_UNIX) as channel:
			channel.connect("/runtime/inference")
			channel.sendall(json.dumps(json.loads(self.rfile.read(length))).encode() + b"\n")
			with channel.makefile("rb") as stream:
				status = stream.readline()
				if status != b"OK\n":
					code = status.removeprefix(b"ERROR ").strip()
					self.send_error(int(code) if code.isdigit() and 400 <= int(code) <= 599 else 400, "inference unavailable")
					return
				self.send_response(200)
				self.send_header("Content-Type", "text/event-stream")
				self.end_headers()
				while chunk := stream.read1(65536):
					self.wfile.write(chunk)

	def log_message(self, *args):
		pass


def underFilter(status):
	"""Whether /proc/self/status shows a seccomp filter (mode 2)."""
	return "Seccomp:\t2" in status.splitlines()


def main():
	if not underFilter(pathlib.Path("/proc/self/status").read_text()):
		raise RuntimeError("no seccomp filter: refusing to start OpenCode")
	sys.path.insert(0, "/runtime")
	from driver import landlock
	if not landlock.available():
		raise RuntimeError("Landlock ABI 3 required")
	landlock.restrictProcess(["/work", "/tmp", "/dev/null", "/dev/shm", "/session"], ["/usr", "/proc", "/dev", "/runtime"])
	request = json.loads(pathlib.Path("/runtime/request").read_text())
	with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Bridge) as server:
		threading.Thread(target=server.serve_forever, daemon=True).start()
		settings = request["settings"]
		settings["providers"]["gateway"]["settings"]["baseURL"] = f"http://127.0.0.1:{server.server_port}/v1"
		path = pathlib.Path.home() / ".config/opencode/opencode.json"
		path.parent.mkdir(parents=True)
		path.write_text(json.dumps(settings))
		session = []
		if request["resume"]:
			check = subprocess.run(["/runtime/opencode", "--standalone", "session", "list", "--format", "json"],
				stdout=subprocess.PIPE, check=True)
			if not any(row["id"] == request["resume"] for row in json.loads(check.stdout)):
				sys.exit("OpenCode session is absent from this role's database")
			session = ["--session", request["resume"]]
		return subprocess.run(["/runtime/opencode", "--standalone", "run", "--format", "json",
			"--title", request["role"], "--agent", "builder", "-m", "gateway/" + request["model"],
			*session, "--", request["prompt"]], check=False).returncode


if __name__ == "__main__":
	sys.exit(main())
