"""Route one model through a host-owned inference endpoint."""

import contextlib
import http.client
import json
import os
import pathlib
import shutil
import socket
import socketserver
import threading
from urllib.parse import urlsplit

from driver import config, git, project_test_command, role_guard, role_limits, run_control, topic_tmp
from driver.config import ConfigError

MAX_REQUEST = 16 * 1024 * 1024
CHAT_KEYS = ("model", "stream", "messages", "tools", "temperature", "top_p")
MESSAGE_KEYS = ("role", "content", "name", "tool_calls", "tool_call_id", "reasoning_content")
SECCOMP_PATH = "opencode"  # the name of this sandbox's differences in home.json: gate_sandbox seccomp_opencode_*


def reserveRequest(server):
	"""The worktree lock serializes role attempts. This single-threaded server reserves before dispatch."""
	if server.limit is None:
		return True
	try:
		record = run_control.readJson(server.counter)
		count = 0 if record is None and not server.counter.exists() else record["requests"]
		if type(count) is not int or count < 0:
			raise ValueError("invalid request count")
		if count >= server.limit:
			server.refusal = f"OpenCode role request limit reached ({server.limit})"
			return False
		run_control.writeJson(server.counter, {"requests": count + 1})
		return True
	except (OSError, ValueError, KeyError, TypeError):
		server.refusal = "OpenCode request counter unavailable"
		return False


def chatRequest(data):
	"""Forward text chat and client-side functions only. Reject remote tools and media URLs, naming what was refused."""
	result = {key: data[key] for key in CHAT_KEYS if key in data}
	for tool in listOf(result, "tools"):
		checkTool(tool)
	for message in listOf(result, "messages"):
		checkMessage(message)
	return result


def listOf(value, key):
	entries = value.get(key) or []
	if not isinstance(entries, list):
		raise ValueError(f"unsupported {key}: not a list")
	return entries


def checkFields(value, allowed, what):
	if not isinstance(value, dict):
		raise ValueError(f"unsupported {what}")
	unknown = sorted(set(value) - set(allowed))
	if unknown:
		raise ValueError(f"unsupported {what} field: {', '.join(unknown)}")


def checkTool(tool):
	checkFields(tool, ("type", "function"), "tool")
	if tool.get("type") != "function":
		raise ValueError("unsupported tool type")
	checkFields(tool.get("function"), ("name", "description", "parameters", "strict"), "function")


def checkMessage(message):
	checkFields(message, MESSAGE_KEYS, "message")
	for call in listOf(message, "tool_calls"):
		checkToolCall(call)
	checkContent(message.get("content"))


def checkToolCall(call):
	checkFields(call, ("id", "type", "function", "extra_content"), "tool call")
	if call.get("type") != "function":
		raise ValueError("unsupported tool call type")
	if "extra_content" in call and not isThoughtSignature(call["extra_content"]):
		raise ValueError("unsupported extra_content")


def isThoughtSignature(extra):
	"""Gemini needs its own signature back with each tool call. Nothing else may travel in extra_content."""
	if not isinstance(extra, dict) or set(extra) != {"google"}:
		return False
	google = extra["google"]
	return isinstance(google, dict) and set(google) == {"thought_signature"} and isinstance(google["thought_signature"], str)


def checkContent(content):
	if content is None or isinstance(content, str):
		return
	if not isinstance(content, list) or not all(isTextPart(part) for part in content):
		raise ValueError("unsupported content")


def isTextPart(part):
	return isinstance(part, dict) and set(part) == {"type", "text"} and part["type"] == "text"


class Inference(socketserver.StreamRequestHandler):
	"""Accept one JSON line, fix the model and route, and stream only the response body."""

	def handle(self):
		self.server.peer = self.connection
		self.connection.settimeout(self.server.timeoutSeconds)
		try:
			if not self.server.closing.is_set():
				self.relay()
		except (ValueError, TypeError, OSError, http.client.HTTPException):
			return
		finally:
			self.server.peer = None

	def relay(self):
		data = self.readChat()
		if data is None:
			return
		if not reserveRequest(self.server):
			self.wfile.write(b"ERROR request limit\n")
			return
		self.forward(data)

	def readChat(self):
		"""The request to forward, or None when the line is not one for the selected model or is refused."""
		line = self.rfile.readline(MAX_REQUEST + 1)
		if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
			return None
		data = json.loads(line)
		if not isinstance(data, dict) or data.get("model") != self.server.model or data.get("stream") is not True:
			return None
		try:
			return chatRequest(data)
		except ValueError as error:
			self.server.rejected = str(error)
			self.wfile.write(b"ERROR rejected\n")
			return None

	def forward(self, data):
		url = self.server.url
		connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
		client = connection(url.hostname, url.port, timeout=self.server.timeoutSeconds)
		try:
			client.connect()
			self.server.upstream = client.sock
			if self.server.closing.is_set():
				return
			if self.server.effort:
				data["reasoning_effort"] = self.server.effort
			data["max_tokens"] = self.server.maxOutput
			data["stream_options"] = {"include_usage": True}
			client.request("POST", url.path.rstrip("/") + "/chat/completions", json.dumps(data), self.server.headers)
			self.stream(client.getresponse())
		finally:
			client.close()
			self.server.upstream = None

	def stream(self, response):
		if response.status != 200:
			self.wfile.write(f"ERROR {response.status}\n".encode())
			return
		self.wfile.write(b"OK\n")
		while chunk := response.read1(65536):
			self.wfile.write(chunk)


def requestHeaders(auth):
	headers = {"Content-Type": "application/json"}
	if auth["type"] == "api_key":
		key = os.environ.get(auth["env"], "")
		if not key or not key.isascii() or not key.isprintable() or any(c.isspace() for c in key):
			raise ConfigError("missing or invalid gateway credential")
		headers["Authorization"] = "Bearer " + key
	return headers


def configure(server, profile, timeout, counter):
	server.limit = profile.get("max_requests")
	server.counter = counter
	if server.limit is not None and counter is None:
		raise ConfigError("a role request limit requires a run counter")
	server.refusal = server.rejected = ""
	server.peer = server.upstream = None
	server.closing = threading.Event()
	server.url = urlsplit(profile["provider"]["base_url"])
	server.model = profile["model"]["id"]
	server.maxOutput = profile["model"]["max_output"]
	server.effort = profile["effort"]
	server.timeoutSeconds = timeout


def disconnect(server):
	server.closing.set()
	for connection in (server.peer, server.upstream):
		if connection is not None:
			with contextlib.suppress(OSError):
				connection.shutdown(socket.SHUT_RDWR)


@contextlib.contextmanager
def inferenceSocket(path, profile, timeout, counter=None):
	headers = requestHeaders(profile["provider"]["auth"])
	with socketserver.UnixStreamServer(str(path), Inference) as server:
		server.headers = headers
		configure(server, profile, timeout, counter)
		thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
		thread.start()
		try:
			yield server
		finally:
			disconnect(server)
			server.shutdown()
			thread.join()


def packReachable(root, revisions, objects):
	"""Copies into objects only what the revisions and this worktree's index reach: no other branch or stash."""
	listed = git.git(root, "rev-list", "--objects", "--single-worktree", "--indexed-objects", *revisions)
	(objects / "pack").mkdir(parents=True, exist_ok=True)
	# git writes its temporary pack into the object directory and renames it: that must be on the destination's filesystem.
	borrowed = {"GIT_OBJECT_DIRECTORY": str(objects),
		"GIT_ALTERNATE_OBJECT_DIRECTORIES": os.path.join(git.gitDirs(root)[1], "objects")}
	git.git(root, "pack-objects", "-q", str(objects / "pack/view"), stdin=listed, env=borrowed)


def gitView(args, scratch, root, gitDir, common):
	"""Expose HEAD and the index without host Git config, hooks, refs or writable metadata."""
	view = scratch / "git"
	for name in ("refs", "info"):
		(view / name).mkdir(parents=True)
	(view / "index").touch()
	(view / "info/exclude").write_text("/.mcp.json\n")
	branch = git.git(root, "symbolic-ref", "HEAD").strip()
	(view / "HEAD").write_text(f"ref: {branch}\n")
	head = view / branch
	head.parent.mkdir(parents=True)
	head.write_text(git.git(root, "rev-parse", "--verify", "HEAD"))
	revisions = ["HEAD"]
	target = git.targetBranchOf(root, root)
	if target:
		# related-tests sees a standalone checkout and compares against origin/<current branch>.
		base = view / "refs/remotes/origin" / branch.removeprefix("refs/heads/")
		base.parent.mkdir(parents=True)
		base.write_text(git.git(root, "rev-parse", "--verify", target))
		revisions.append(target)
	packReachable(root, revisions, view / "objects")
	shallow = pathlib.Path(common) / "shallow"
	if shallow.is_file():
		shutil.copyfile(shallow, view / "shallow")
	pointer = scratch / "pointer"
	pointer.write_text("gitdir: /runtime/git\n")
	args.extend(["--ro-bind", str(pointer), "/work/.git", "--ro-bind", str(view), "/runtime/git",
		"--ro-bind", str(pathlib.Path(gitDir) / "index"), "/runtime/git/index", "--setenv", "GIT_OPTIONAL_LOCKS", "0"])


def toolMounts(args):
	"""The offline tools (uv, ruff, the wheels), the home config and the two helper scripts. The global CLAUDE.md stays
	out: it is mostly session and role orchestration, and a small local model pays for it in context."""
	args.extend(["--setenv", "UV_CACHE_DIR", "/tmp/uv-cache", "--setenv", "UV_OFFLINE", "1"])
	programs = {"uv": shutil.which(config.driverUvCommand()[0]) or shutil.which("uv"), "ruff": shutil.which("ruff")}
	for name, path in programs.items():
		if path:
			args.extend(["--ro-bind", path, "/tmp/home/.local/bin/" + name])
	wheels = pathlib.Path(config.wheelsDir())
	if wheels.is_dir():
		args.extend(["--ro-bind", str(wheels), "/tmp/home/.cache/claude-wheels"])
	args.extend(["--ro-bind", str(config.CONFIG_DIR / "home.json"), "/tmp/home/.claude/config/home.json"])
	for name in ("bin/related-tests", "suite-log.py"):
		path = config.CONFIG_DIR.parent / "scripts" / name
		if path.is_file():
			args.extend(["--ro-bind", str(path), "/tmp/home/.claude/scripts/" + name])


def mcpRecord(cwd):
	"""Where the placeholder of this worktree is noted: in its git dir, which no role can write."""
	return pathlib.Path(git.gitDirs(cwd)[0]) / "opencode-mcp-placeholder.json"


def identityOf(path):
	info = path.lstat()
	return {"device": info.st_dev, "inode": info.st_ino}


def removePlaceholder(path, record):
	"""Removes the recorded mount point, only while it is still that same empty read-only file."""
	saved = run_control.readJson(record)
	if saved is None:
		return
	if role_guard.isPlaceholder(path) and saved == identityOf(path):
		path.unlink()
	record.unlink(missing_ok=True)


@contextlib.contextmanager
def protectedMcp(cwd, record):
	"""Supply a mount point only while the role runs, leaving existing user files intact. A killed run leaves the
	mount point behind; the next run of the worktree removes it."""
	path = pathlib.Path(cwd) / ".mcp.json"
	if path.is_symlink():
		raise ValueError("protected path is a symlink: .mcp.json")
	removePlaceholder(path, record)
	if path.exists():
		yield
		return
	path.touch(mode=0o400, exist_ok=False)
	run_control.writeJson(record, identityOf(path))
	try:
		yield
	finally:
		removePlaceholder(path, record)


def linkedDirs(cwd):
	"""(root, git dir, common git dir) of a linked worktree on a topic branch; anything else is refused."""
	topic_tmp.topicOf(cwd)
	gitDir, common = git.gitDirs(cwd)
	root = pathlib.Path(cwd).resolve()
	pointer = root / ".git"
	if (pathlib.Path(common).is_relative_to(root) or role_limits.commonDirOf(gitDir) != common
			or pointer.is_symlink() or not pointer.is_file()):
		raise role_limits.GitLayoutError("OpenCode requires a linked worktree")
	return root, gitDir, common


def protectedMounts(args, scratch, root):
	for name in (".mcp.json", "plans", ".claude", ".hook-only", ".opencode", "opencode.json", "opencode.jsonc"):
		path = root / name
		if path.is_symlink():
			raise ValueError(f"protected path is a symlink: {name}")
		if name == ".mcp.json":
			path = emptyMcp(path, scratch)
		if name == ".hook-only" and path.is_dir():
			args.extend(["--tmpfs", "/work/" + name, "--remount-ro", "/work/" + name])
		elif path.exists():
			args.extend(["--ro-bind", str(path), "/work/" + name])


def emptyMcp(mountPoint, scratch):
	"""The builder sees an empty MCP configuration in place of the worktree's."""
	if not mountPoint.is_file():
		raise ValueError("missing protected MCP mount point")
	path = scratch / "empty-mcp"
	path.write_text("{}")
	return path


def filteredBwrap():
	"""The start of the sandbox line: the coverage-gate binary, which becomes the configured bwrap under the seccomp filter of
	the gates with this sandbox's differences. The driver names the policy here, outside the sandbox; the binary reads it from
	the home's settings and starts nothing when it is missing or malformed. ConfigError when the binary or bwrap can't start."""
	qg = project_test_command.hookLibrary()
	try:
		settings, binary = qg.homeconfig.load("gate_sandbox"), qg.coverageGate()
	except (KeyError, qg.homeconfig.ConfigError) as error:
		raise ConfigError(f"the sandbox settings can't be read: {error}") from error
	problem = qg.bwrapProblem(settings) or qg.coverageGateProblem(binary)
	if problem:
		raise ConfigError(problem)
	return [binary, qg.SECCOMP_EXEC, "--for", SECCOMP_PATH, settings["bwrap_path"]]


def command(cwd, binary, scratch, sessionDir):
	"""The linked checkout and this role’s session store are writable. Its pointer and plan are separate read-only mounts."""
	root, gitDir, common = linkedDirs(cwd)
	args = [*filteredBwrap(), "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--clearenv",
		"--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
		"--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm", "--tmpfs", "/tmp",
		"--bind", str(sessionDir), "/session", "--setenv", "OPENCODE_DB", "/session/state.db",
		"--dir", "/tmp/home", "--setenv", "HOME", "/tmp/home", "--setenv", "PATH", "/tmp/home/.local/bin:/usr/bin",
		"--setenv", "OPENCODE_DISABLE_PROJECT_CONFIG", "true",
		"--bind", str(root), "/work", "--chdir", "/work",
		"--ro-bind", str(binary), "/runtime/opencode",
		"--ro-bind", str(scratch / "request"), "/runtime/request",
		"--ro-bind", str(scratch / "inference"), "/runtime/inference"]
	gitView(args, scratch, root, gitDir, common)
	toolMounts(args)
	protectedMounts(args, scratch, root)
	for name in ("landlock.py", "landlock_rules.py", "config.py", "git.py", "opencode_child.py"):
		args.extend(["--ro-bind", str(pathlib.Path(__file__).with_name(name)), "/runtime/driver/" + name])
	return args + ["--", "/usr/bin/python3", "-I", "-B", "/runtime/driver/opencode_child.py"]
