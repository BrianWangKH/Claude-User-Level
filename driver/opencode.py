"""OpenCode V2 builder roles. Each attempt has a private server and a run-scoped session."""

import hashlib
import json
import re
import pathlib
import shutil
import tempfile

from driver import adapter, config, git, opencode_sandbox, report_json_schema, role_limits, run_status, topic_tmp


def requestFor(role, profile, prompt, cwd, scratch):
	model = profile["model"]
	agent = pathlib.Path(adapter.agentPath(role, cwd)).read_text(encoding="utf-8")
	fence = config.driverValue("driver_frontmatter_fence")
	body = agent.split(fence, 2)[-1] if agent.startswith(fence) else agent
	rules = adapter.rolePromptFile(role, cwd, str(scratch))
	if rules:
		body += "\n" + pathlib.Path(rules).read_text(encoding="utf-8")
	project = pathlib.Path(cwd) / "CLAUDE.md"
	if project.is_file() and not project.is_symlink():
		body += "\nProject instructions from CLAUDE.md:\n" + project.read_text(encoding="utf-8")
	schema = report_json_schema.schemaFor(role)
	body += "\nReturn only a JSON object matching this final report schema:\n" + json.dumps(schema)
	permissions = [{"action": action, "resource": "*", "effect": effect} for action, effect in
		[("*", "deny"), ("read", "allow"), ("edit", "allow"), ("glob", "allow"), ("grep", "allow"), ("shell", "allow")]]
	efforts = model.get("efforts", [])
	reasoning = {"supported": model["capabilities"]["reasoning"], "toggle": "none" in efforts,
		"effort": [level for level in efforts if level != "none"]}
	spec = {"name": model.get("display_name", model["id"]),
		"capabilities": {"tools": True, "reasoning": reasoning},
		"limit": {"context": model["context_size"], "output": model["max_output"]}}
	settings = {
		"providers": {"gateway": {"package": "@opencode/ai/providers/openai-compatible",
			"settings": {"apiKey": "sandbox"}, "models": {model["id"]: spec}}},
		"agents": {"builder": {"system": body, "permissions": permissions}},
	}
	return {"role": role, "model": model["id"], "prompt": prompt, "settings": settings}


def checkSession(session, resume):
	if not isinstance(session, str) or not re.fullmatch(r"ses_[A-Za-z0-9_-]+", session) or (resume and resume != session):
		raise ValueError("unexpected OpenCode session ID")


def sessionEvents(stdout, resume):
	"""(session id, events) of one complete run: one session, no error, ending in a finished step."""
	events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
	if not events or any(event["type"] == "error" or event["sessionID"] != events[0]["sessionID"] for event in events):
		raise ValueError("missing or failed OpenCode stream")
	session = events[0]["sessionID"]
	checkSession(session, resume)
	last = events[-1]
	if last["type"] != "step_finish" or last["part"]["reason"] != "stop":
		raise ValueError("incomplete OpenCode step")
	return session, events


def reportHeader(role, events):
	"""The last step's text as the role's report, checked against its schema."""
	start = max(i for i, event in enumerate(events) if event["type"] == "step_start")
	text = "".join(e["part"]["text"] for e in events[start:] if e["type"] == "text")
	fenced = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.S | re.I)
	header = json.loads(fenced[1] if fenced else text)
	reason = report_json_schema.violation(report_json_schema.schemaFor(role), header)
	if reason:
		raise ValueError(reason)
	if header.get("STATUS") == "BLOCKED":
		header[adapter.BODY_KEY] = adapter.reportBody(header, text)
	return header


def normalize(role, completed, resume=""):
	if completed.returncode != 0:
		return adapter.RoleResult(False, message=f"OpenCode exit {completed.returncode}: {completed.stderr[-600:]}")
	session = ""
	try:
		session, events = sessionEvents(completed.stdout, resume)
		return adapter.RoleResult(True, header=reportHeader(role, events), sessionId=session)
	except (KeyError, TypeError, ValueError) as error:
		# A session id on a failure means the run finished and only its report is wrong: it can be asked for again.
		return adapter.RoleResult(False, message=f"invalid OpenCode report: {error}", sessionId=session)


def outcome(role, completed, resume, proxy):
	"""The role's result; a request the proxy refused is named, so a failure is not read as the model's."""
	if proxy.refusal:
		return adapter.RoleResult(False, message=proxy.refusal, retryFresh=False)
	result = normalize(role, completed, resume)
	if not result.ok and proxy.rejected:
		result.message += f" (inference request rejected: {proxy.rejected})"
	return result


def recordProgress(recorder, model, line):
	"""Record per-step usage without claiming a cloud price or dumping tool output."""
	try:
		event = json.loads(line)
		part = event["part"]
		if event["type"] == "step_finish":
			tokens = part["tokens"]
			cache = tokens.get("cache", {})
			usage = {"input_tokens": tokens["input"], "output_tokens": tokens["output"],
				"cache_read_input_tokens": cache.get("read", 0), "cache_creation_input_tokens": cache.get("write", 0)}
			recorder.recordAssistant({"id": part["id"], "model": model, "usage": usage})
		elif event["type"] == "tool_use":
			recorder.recordToolUse({"id": part["id"], "name": part["tool"]})
	except Exception:  # noqa: BLE001 - progress is best effort, like ProgressRecorder.feed
		pass


def sessionPaths(run, role, cwd, profile):
	"""Only the leaf database directory enters the sandbox. The per-role counter remains outside."""
	base = pathlib.Path(config.driverValue("driver_state_dir")).expanduser()
	runDir = base / run_status.validateRunId(run)
	topic_tmp.ownRealDir(runDir)
	root = pathlib.Path(cwd).resolve()
	if runDir.resolve().is_relative_to(root):
		raise ValueError("driver state inside the worktree")
	identity = [str(root), profile["model"]["provider"], profile["model"]["id"], profile["provider"]]
	key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
	folder = runDir
	for name in ("opencode", role, key):
		folder = folder / name
		folder.mkdir(mode=0o700, exist_ok=True)
		topic_tmp.ownRealDir(folder)
	return folder, folder.parent / "requests.json"


class RuntimeRunner(adapter.RoleRunner):
	"""A RoleRunner that sends the roles in roleRuntimes to their own runtime and keeps the rest on Claude."""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.roleRuntimes = {}

	def runRole(self, role, promptMd, budgetUsd, cwd, resumeSession="", upgraded=False, runId=""):
		if role in self.roleRuntimes:
			return self.roleRuntimes[role].run(self, role, promptMd, cwd, resumeSession, runId)
		if resumeSession.startswith("ses_"):
			return adapter.RoleResult(False, message="cannot resume an OpenCode session with Claude")
		return super().runRole(role, promptMd, budgetUsd, cwd, resumeSession, upgraded)


class OpenCodeRunner:
	def __init__(self, profile):
		self.profile = profile
		self.model = profile["model"]["provider"] + "/" + profile["model"]["id"]

	def launch(self, runner, args, cwd, timeout, recorder, resume):
		"""One CLI process in the sandbox, with its own progress record."""
		if recorder:
			recorder.begin(resume, effort=self.profile.get("effort"), runtime="opencode")
		onLine = (lambda line: recordProgress(recorder, self.model, line)) if recorder else None
		return runner.executor(args, cwd, timeout, onLine=onLine)

	def run(self, runner, role, prompt, cwd, resumeSession, runId):
		if resumeSession and not resumeSession.startswith("ses_"):
			return adapter.RoleResult(False, message="incompatible OpenCode session")
		try:
			binary = shutil.which(config.runtimeValue("driver_opencode_command"))
			if not binary:
				raise FileNotFoundError("OpenCode V2 executable unavailable")
			sessionDir, counter = sessionPaths(runId, role, cwd, self.profile)
			timeout = runner.timeoutOf(role)
			record = opencode_sandbox.mcpRecord(cwd)
			with opencode_sandbox.protectedMcp(cwd, record), tempfile.TemporaryDirectory(prefix="opencode-", dir="/tmp") as directory:
				scratch = pathlib.Path(directory)
				request = requestFor(role, self.profile, prompt, cwd, scratch)
				request["resume"] = resumeSession
				(scratch / "request").write_text(json.dumps(request), encoding="utf-8")
				args = opencode_sandbox.command(cwd, binary, scratch, sessionDir)
				recorder = runner.recorderFor(role, cwd)
				with opencode_sandbox.inferenceSocket(scratch / "inference", self.profile, timeout, counter) as proxy:
					def launch():
						return self.launch(runner, args, cwd, timeout, recorder, request["resume"])
					result = outcome(role, launch(), resumeSession, proxy)
					if not result.ok and result.sessionId:
						request.update(resume=result.sessionId, prompt=config.driverValue("driver_report_retry_prompt"))
						(scratch / "request").write_text(json.dumps(request), encoding="utf-8")
						result = outcome(role, launch(), result.sessionId, proxy)
				return result
		except (OSError, ValueError, RuntimeError, adapter.RolePromptError, config.ConfigError,
				topic_tmp.TopicError, topic_tmp.TmpDirError, git.GitError,
				role_limits.GitLayoutError) as error:
			return adapter.RoleResult(False, message=f"OpenCode cannot start: {error}")
