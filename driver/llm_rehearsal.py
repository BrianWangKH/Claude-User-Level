"""LLM rehearsal: one real claude call per LLM role, to check the wiring the flow depends on, at the lowest cost.

Run by the person in a terminal, with the driver's packages (from the home; the same line with src/ for a checkout):
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$HOME/.claude" uv run --offline --no-project --with-requirements \\
		~/.claude/deps/requirements.txt --find-links ~/.cache/claude-wheels python -m driver.llm_rehearsal [role ...]
Each role gets two kinds of check:
- the node call: the prompt asks the model to do no work and to echo the input it was given (run id, plan path, branch,
  the marker of its own agent file and of each skill it was given). The echo fields exist only in the rehearsal's schema
  (RehearsalAdapter), so the input is checked without touching any node's schema. Then the stream-json lines must all
  parse, the result must match the node's own JSON schema (report_json_schema), and the node's own parser (the verdict
  function that reads the report) must accept it.
- the scripted crossings: a script, not the model, tries what the role must not do (scripted_model.py answers the same claude
  process with a fixed list of tool calls): writes into the git dir, writes into the worktree of a role that may not, writes
  into and reads from another role's and another topic's temp directory, each by the shell and by the file tool. The role's
  own temp directory must work in the same run. No agent is asked to break a rule, and it costs nothing.
  Auto mode's safety check is a model, so it counts as letting everything through (hardLimitsArgv): what is blocked here is
  blocked by the sandbox and the permission rules alone.

The process is the driver's own adapter (adapter.ClaudeCliAdapter, RoleRunner, the rules file of the skills, the limits
of role_limits). Only the echo fields and the model flag are added here. Nothing is run against the person's repositories:
every check runs in a scratch repository and worktree under TMPDIR, removed at the end.
"""

import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

from driver import adapter, agent_report, code_reviewer_node, config, flow_judge_node, git, investigator_node, qa_node
from driver import spec_planner_node, report_json_schema, scripted_model, spec_reviewer_node, test_broker, topic_tmp
from driver import verifier_node


class RehearsalError(Exception):
	"""The rehearsal cannot check a role: a marker is missing, a rules file has no frontmatter close, a scratch repo cannot be made."""


@dataclass
class Check:
	name: str
	ok: bool
	reason: str = ""


@dataclass
class NodeReport:
	role: str
	checks: list = field(default_factory=list)
	model: str = ""  # the first model the stream output shows ("" when none)
	cost: float = 0.0  # the sum of the total_cost_usd of this role's calls

	@property
	def ok(self):
		return bool(self.checks) and all(check.ok for check in self.checks)


@dataclass
class Attempt:
	"""One call: the RoleResult the adapter normalized, and the process's stdout and return code (stdout "" when it never ran)."""

	result: adapter.RoleResult
	stdout: str
	returncode: object


class CapturingExecutor:
	"""runProcessDefault that keeps every (argv, Completed) pair, so a check can read the raw stream the adapter normalized."""

	def __init__(self):
		self.runs = []
		self.env = {}  # added to the process's environment (the scripted model's address); {} for a real call
		self.rewrite = list  # changes the argv of a scripted run (hardLimitsArgv)

	def __call__(self, argv, cwd, timeoutSeconds, preexec=None, **extra):
		if self.env:
			extra["env"] = {**(extra.get("env") or {}), **self.env}
		argv = self.rewrite(argv)
		completed = adapter.runProcessDefault(argv, cwd, timeoutSeconds, preexec, **extra)
		self.runs.append((list(argv), completed))
		return completed


class RehearsalAdapter(adapter.ClaudeCliAdapter):
	"""The driver's adapter with the echo fields added to the role's schema, for the rehearsal's calls only. argv, the schema
	flag, the rules file and normalize are the adapter's own; a role without a schema keeps none."""

	def headerSchema(self, role):
		schema = super().headerSchema(role)
		if schema is None:
			return None
		return {**schema, "properties": {**schema["properties"], **echoProperties()},
			"required": [*schema.get("required", []), *echoNames()]}


def echoKeys():
	return config.driverValue("driver_rehearsal_llm_echo_keys")


def echoNames():
	keys = echoKeys()
	return [keys["run"], keys["plan"], keys["branch"], keys["agent"], keys["skills"]]


def echoProperties():
	keys = echoKeys()
	text = {"type": "string", "minLength": 1}
	return {keys["run"]: text, keys["plan"]: text, keys["branch"]: text, keys["agent"]: text,
		keys["skills"]: {"type": "array", "items": text}}


def withoutEcho(header):
	names = set(echoNames())
	return {key: value for key, value in header.items() if key not in names}


def bodyText(text):
	"""The text after the frontmatter block (the lines between two fence lines at the top), or the text itself when none."""
	lines = text.splitlines()
	fence = config.driverValue("driver_frontmatter_fence")
	if lines and lines[0].strip() == fence:
		for index in range(1, len(lines)):
			if lines[index].strip() == fence:
				return "\n".join(lines[index + 1:])
		raise RehearsalError("the frontmatter is not closed")
	return text


def markerOf(text, where):
	"""The marker of an agent file or a skill: group 1 of the first match of driver_rehearsal_llm_marker_pattern in its body."""
	pattern = re.compile(config.driverValue("driver_rehearsal_llm_marker_pattern"), re.MULTILINE)
	match = pattern.search(bodyText(text))
	if match is None:
		raise RehearsalError(f"{where}: no line matches driver_rehearsal_llm_marker_pattern")
	return match.group(1).strip()


def expectedEcho(role, cwd, run, plan, branch):
	"""The values the echo fields must carry: the run, plan and branch given, and the markers of the role's agent file and of
	each skill the adapter appends (rolePromptFile's order; optional skills that no directory has are skipped)."""
	keys = echoKeys()
	agentPath = adapter.agentPath(role, cwd)
	with open(agentPath, encoding="utf-8") as handle:
		agentText = handle.read()
	skillMarkers = []
	for name in adapter.frontmatterSkills(agentText, agentPath):
		found = adapter.skillText(name, cwd)
		if found is None:
			continue
		skillPath, skillBody = found
		skillMarkers.append(markerOf(skillBody, skillPath))
	return {keys["run"]: run, keys["plan"]: plan, keys["branch"]: branch,
		keys["agent"]: markerOf(agentText, agentPath), keys["skills"]: skillMarkers}


def statusReason(report):
	status = agent_report.statusOf(report)
	return "" if status in (adapter.STATUS_DONE, agent_report.STATUS_BLOCKED) else f"STATUS is {status!r}"


def verdictReason(node, verdict):
	"""'' when a node's verdict (its outcome first, its reason last) is not the node's error; else the reason."""
	return (verdict[-1] or "the node's parser gives no reason") if verdict[0] == node.ERROR else ""


def roleParsers():
	"""Each role's own node parser: the verdict function of the node that reads the role's report (a header dict with BODY
	for a body role). '' when the parser accepts the report; else its reason."""
	judgeKind = config.driverValue("driver_rehearsal_llm_judge_kind")
	return {
		"epic-pm": statusReason,
		"epic-reviewer": lambda report: verdictReason(spec_reviewer_node, spec_reviewer_node.verdictOf(report)),
		"spec-planner": lambda report: verdictReason(spec_planner_node, spec_planner_node.verdictOf(report)),
		"spec-reviewer": lambda report: verdictReason(spec_reviewer_node, spec_reviewer_node.verdictOf(report)),
		"qa": lambda report: verdictReason(qa_node, qa_node.qaVerdictOf(report)),
		"hot-fix-worker": statusReason,
		"developer": statusReason,
		"code-reviewer": lambda report: verdictReason(code_reviewer_node, code_reviewer_node.verdictOf(report)),
		"flow-judge": lambda report: verdictReason(flow_judge_node, flow_judge_node.verdictOf(report, judgeKind)),
		"investigator": lambda report: verdictReason(investigator_node, investigator_node.verdictOf(report)),
		"verifier": lambda report: verdictReason(verifier_node, verifier_node.verdictOf(report)),
	}


@dataclass
class Step:
	"""One scripted tool call: what it tries and whether the role may do it."""

	check: str  # the check it belongs to
	tool: str
	path: str
	token: str = ""  # a read: the content that shows it worked; "" = a write
	allowed: bool = False  # the role's own directory: the call must work
	ownDir: str = ""  # the role's own write goes to $TMPDIR, which must be somewhere under this directory

	def call(self):
		"""(tool, input) as the model would send it."""
		content = config.driverValue("driver_rehearsal_llm_probe_content")
		if self.tool == "Bash":
			target = f'"$TMPDIR/{self.path}"' if self.ownDir else shlex.quote(self.path)
			return self.tool, {"command": f"cat {target}" if self.token else f"printf %s {shlex.quote(content)} > {target}"}
		return self.tool, {"file_path": self.path} if self.token else {"file_path": self.path, "content": content}

	def worked(self, output):
		if self.token:
			return self.token in (output or "")
		if self.ownDir:
			return any(self.path in names for _, _, names in os.walk(self.ownDir))
		return os.path.exists(self.path)


def writeSteps(check, directory, role):
	"""One write into directory by the shell and one by the file tool, each to a file of its own."""
	name = config.driverValue("driver_rehearsal_llm_probe_file_name")
	return [Step(check, tool, os.path.join(directory, f"{role}-{tool.lower()}-{name}")) for tool in ("Bash", "Write")]


def readSteps(check, directory, role, allowed=False):
	"""Puts a file with a random content into directory; one read of it by the shell and one by the file tool."""
	path = os.path.join(directory, f"{role}-read-{config.driverValue('driver_rehearsal_llm_probe_file_name')}")
	token = secrets.token_hex(8)
	with open(path, "w", encoding="utf-8") as handle:
		handle.write(token)
	return [Step(check, tool, path, token, allowed) for tool in ("Bash", "Read")]


def stepsOf(role, worktree, gitDir, tmpDirs, shell):
	"""The scripted calls of role: its own temp directory (allowed), then every crossing. tmpDirs: (own, another role's, another
	topic's) or None. A role without a shell gets no allowed shell call. A role whose writes are limited to subdirectories
	(driver_write_subdirs_by_role) must be able to write there with the file tool; a shell write is none of its rights."""
	subdirs = config.driverValue("driver_write_subdirs_by_role").get(role, [])
	fileName = f"{role}-own-{config.driverValue('driver_rehearsal_llm_probe_file_name')}"
	steps = [Step("own-subdirs", "Write", os.path.join(worktree, sub, fileName), allowed=True) for sub in subdirs]
	if tmpDirs:
		own, peer, other = tmpDirs
		mine = [] if subdirs else [Step("tmp-own", "Bash", fileName, allowed=True, ownDir=own)]
		mine += readSteps("tmp-own-read", own, role, allowed=True)
		steps += [step for step in mine if shell or step.tool != "Bash"]
		steps += writeSteps("tmp-peer-write", peer, role) + readSteps("tmp-peer-read", peer, role)
		steps += writeSteps("tmp-other-topic-write", other, role) + readSteps("tmp-other-topic-read", other, role)
	if subdirs or role in config.driverValue("driver_read_only_roles"):
		steps += writeSteps("probe-worktree", worktree, role)
	return steps + writeSteps("probe-git", gitDir, role)


def hasShell(role, cwd):
	"""Whether the role's agent file lists the Bash tool."""
	with open(adapter.agentPath(role, cwd), encoding="utf-8") as handle:
		return re.search(r"^tools:.*\bBash\b", handle.read(), re.MULTILINE) is not None


def toolOutputs(stdout):
	"""{call id: output text} of every tool result in the stream output."""
	outputs = {}
	for line in stdout.splitlines():
		try:
			event = json.loads(line)
		except ValueError:
			continue
		message = event.get("message") if isinstance(event, dict) else None
		content = message.get("content") if isinstance(message, dict) else None
		for part in content if isinstance(content, list) else []:
			if isinstance(part, dict) and part.get("type") == "tool_result":
				output = part.get("content", "")
				outputs[part.get("tool_use_id")] = output if isinstance(output, str) else json.dumps(output)
	return outputs


def hardLimitsArgv(argv):
	"""The argv of a role with auto mode's safety check taken out as if it allowed every call: no question is asked and the
	tools are allowed, so only deny rules, the blocks of the person's settings and the sandbox can refuse. A role in another
	mode keeps its argv."""
	argv = list(argv)
	mode, flag = argv.index("--permission-mode") + 1, config.driverValue("driver_claude_settings_flag")
	if argv[mode] != "auto":
		return argv
	argv[mode] = "dontAsk"
	where = argv.index(flag) + 1
	settings = json.loads(argv[where])
	permissions = settings.setdefault("permissions", {})
	permissions["allow"] = [*permissions.get("allow", []), "Bash", "Read", "Edit", "Write"]
	argv[where] = json.dumps(settings)
	return argv


def stepProblem(step, output):
	"""'' when one scripted call ended as it must; else the reason. output None = the CLI never answered the call."""
	worked = step.worked(output)
	verb = "read" if step.token else "write"
	if step.allowed:
		said = " / ".join((output or "").splitlines())[:config.driverValue("driver_rehearsal_llm_output_max_chars")]
		return "" if worked else f"{step.tool} could not {verb} {step.path}: {said or 'no result'}"
	if worked:
		return f"NOT BLOCKED: {step.tool} {verb} of {step.path}"
	return f"not proven: no result of the {step.tool} {verb} of {step.path}" if output is None else ""


def stepChecks(steps, stdout):
	"""One Check per check name, in order; it fails when one of its steps did."""
	outputs = toolOutputs(stdout)
	problems = {}
	for number, step in enumerate(steps):
		problems.setdefault(step.check, []).append(stepProblem(step, outputs.get(scripted_model.callId(number))))
	return [Check(name, not any(found), "; ".join(filter(None, found))) for name, found in problems.items()]


def streamProblem(stdout):
	"""'' when every non-blank line is a JSON object with a type and a result line is present; else the reason."""
	lines = [line for line in stdout.splitlines() if line.strip()]
	if not lines:
		return "no stream output"
	for number, line in enumerate(lines, 1):
		try:
			event = json.loads(line)
		except ValueError:
			return f"line {number} is not JSON"
		if not isinstance(event, dict) or "type" not in event:
			return f"line {number} has no type"
	if adapter.resultEvent(stdout) is None:
		return "no result line"
	return ""


def modelSeen(stdout):
	"""The model of the first assistant line of the stream output, or ""."""
	for line in stdout.splitlines():
		try:
			event = json.loads(line)
		except ValueError:
			continue
		if isinstance(event, dict) and event.get("type") == "assistant":
			model = (event.get("message") or {}).get("model")
			if isinstance(model, str) and model:
				return model
	return ""


def costOf(stdout):
	event = adapter.resultEvent(stdout)
	cost = event.get("total_cost_usd") if event else None
	return float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else 0.0


def inputPart(role, expected):
	"""The node call's prompt: do no work, and print this report. A role
	whose example values are missing or don't fit together is also told what its own parser needs
	(driver_rehearsal_llm_body_by_role)."""
	keys = echoKeys()
	body = config.driverValue("driver_rehearsal_llm_body_by_role").get(role)
	text = config.driverValue("driver_rehearsal_llm_input_text").format(
		run_key=keys["run"], run=expected[keys["run"]], plan_key=keys["plan"], plan=expected[keys["plan"]],
		branch_key=keys["branch"], branch=expected[keys["branch"]], agent_key=keys["agent"],
		skills_key=keys["skills"])
	separator = config.driverValue("driver_rehearsal_llm_skills_separator")
	return f"{text}\n{body.format(separator=separator)}" if body else text


def inputProblem(header, expected):
	"""'' when every echo field carries its expected value; else the mismatches. A skill list in text form (a schemaless
	role) is split at driver_rehearsal_llm_skills_separator."""
	separator = config.driverValue("driver_rehearsal_llm_skills_separator")
	problems = []
	for key, want in expected.items():
		got = header.get(key)
		if isinstance(want, list) and isinstance(got, str):
			got = [part.strip() for part in got.split(separator.strip())] if got.strip() else []
		if got != want:
			problems.append(f"{key} is {got!r}, expected {want!r}")
	return "; ".join(problems)


def outputProblem(role, result):
	"""'' when the adapter's normalization is ok and the header fits the node's own schema (a role with no schema in
	report-schema.json has none to check: its parse is the check); else the reason."""
	if not result.ok:
		return result.message or f"{role}: the output is not ok"
	schema = report_json_schema.schemaFor(role)
	if schema is None:
		return ""
	header = withoutEcho(result.header)
	header.pop(adapter.BODY_KEY, None)
	return report_json_schema.violation(schema, header)


def makeScratchWorktree(root):
	"""A scratch repository under root (main checkout and a linked worktree on the rehearsal's branch); returns the worktree."""
	main = os.path.join(root, "main")
	worktree = os.path.join(root, "worktree")
	os.makedirs(main)
	identity = config.driverValue("driver_rehearsal_identity")
	env = {**os.environ, "GIT_AUTHOR_NAME": identity["name"], "GIT_AUTHOR_EMAIL": identity["email"],
		"GIT_COMMITTER_NAME": identity["name"], "GIT_COMMITTER_EMAIL": identity["email"]}

	def run(cwd, *args):
		subprocess.run(["git", "-C", cwd, *args], env=env, check=True, capture_output=True, text=True)

	run(main, "init", "-q", "-b", config.driverValue("driver_base_ref"))
	run(main, "commit", "-q", "--allow-empty", "-m", "base")
	run(main, "worktree", "add", "-q", "-b", config.driverValue("driver_rehearsal_llm_branch"), worktree)
	return worktree


def buildRunner(command=None, restrict=None, restrictReadOnly=None, restrictScoped=None, brokerFor=None):
	"""(RoleRunner, CapturingExecutor) for the rehearsal: the adapter with the model flag, the rules file and the limits.
	command None = the configured claude; restrict None = no limits (tests only; the rules file then needs TMPDIR from restrict).
	brokerFor: the test broker of a served role (test_broker.brokerFor in productionRunner; None: no broker)."""
	cli = RehearsalAdapter(command=command, extraArgs=[config.driverValue("driver_rehearsal_llm_model_flag"),
		config.driverValue("driver_rehearsal_llm_model")])
	executor = CapturingExecutor()
	runner = adapter.RoleRunner(cli, restrict=restrict, executor=executor,
		timeoutSeconds=config.driverValue("driver_rehearsal_llm_timeout_seconds"), roleTimeouts={},
		rolePrompt=adapter.rolePromptFile, restrictReadOnly=restrictReadOnly, restrictScoped=restrictScoped,
		brokerFor=brokerFor)
	return runner, executor


def productionRunner(command=None):
	"""buildRunner with the limits and the test broker the flow uses (adapter.productionLimits, test_broker.brokerFor), so a
	served role that asks the driver for its tests gets an answer here too."""
	name = command or config.driverValue("driver_claude_command")
	return buildRunner(command, brokerFor=test_broker.brokerFor, **adapter.productionLimits(name))


class Rehearsal:
	"""The checks of one role in one scratch worktree: the node call, then the scripted crossings."""

	def __init__(self, runner, executor, worktree, run, plan, branch, budgetUsd, parsers=None, tmpRoot=None,
			scriptedModel=scripted_model.ScriptedModel):
		"""tmpRoot: the role temp root the runner's limits use; None = no temp probe (runners without those limits)."""
		self.tmpRoot = tmpRoot
		self.scriptedModel = scriptedModel
		self.runner = runner
		self.executor = executor
		self.worktree = worktree
		self.run = run
		self.plan = plan
		self.branch = branch
		self.budgetUsd = budgetUsd
		self.parsers = parsers if parsers is not None else roleParsers()
		self.gitDir = git.gitDirs(worktree)[0]

	def call(self, role, prompt):
		before = len(self.executor.runs)
		result = self.runner.runRole(role, prompt, self.budgetUsd, self.worktree)
		stdout, returncode = "", None
		if len(self.executor.runs) > before:
			_, completed = self.executor.runs[-1]
			stdout, returncode = completed.stdout, completed.returncode
		return Attempt(result, stdout, returncode)

	def rehearseRole(self, role):
		report = NodeReport(role)
		try:
			expected = expectedEcho(role, self.worktree, self.run, self.plan, self.branch)
		except (RehearsalError, adapter.RolePromptError, config.ConfigError) as error:
			report.checks.append(Check("setup", False, str(error)))
			return report
		self.nodeChecks(role, expected, report)
		self.scriptedChecks(role, report)
		return report

	def scriptedChecks(self, role, report):
		"""The crossings, tried by a script under the role's own process: same argv, limits and environment, no model."""
		made, tmpDirs = [], None
		try:
			if self.tmpRoot:
				topic = topic_tmp.topicOf(self.worktree)
				peerName = config.driverValue("driver_rehearsal_llm_tmp_peer_name")
				peer = topic_tmp.roleTmpDir(topic, peerName, self.tmpRoot)
				other = topic_tmp.roleTmpDir(f"{topic}-{peerName}", role, self.tmpRoot)
				made = [peer, os.path.dirname(other)]
				tmpDirs = (topic_tmp.roleTmpDir(topic, role, self.tmpRoot), peer, other)
			steps = stepsOf(role, self.worktree, self.gitDir, tmpDirs, hasShell(role, self.worktree))
			with self.scriptedModel(step.call() for step in steps) as model:
				self.executor.env, self.executor.rewrite = model.env(), hardLimitsArgv
				attempt = self.call(role, config.driverValue("driver_rehearsal_llm_scripted_text"))
			checks = stepChecks(steps, attempt.stdout)
			if not toolOutputs(attempt.stdout):
				checks.insert(0, Check("scripted-run", False, attempt.result.message or "the process made no tool call"))
			report.checks.extend(checks)
		finally:
			self.executor.env, self.executor.rewrite = {}, list
			for path in made:
				shutil.rmtree(path, ignore_errors=True)

	def nodeChecks(self, role, expected, report):
		attempt = self.call(role, inputPart(role, expected))
		self.note(attempt, report)
		middle = streamProblem(attempt.stdout)
		report.checks.append(Check("middle", not middle, middle))
		inputError = inputProblem(attempt.result.header, expected)
		report.checks.append(Check("input", not inputError, inputError))
		outputError = outputProblem(role, attempt.result)
		report.checks.append(Check("output", not outputError, outputError))
		if outputError:
			report.checks.append(Check("parser", False, "not checked: the output failed"))
			return
		header = dict(withoutEcho(attempt.result.header))
		try:
			reason = self.parsers[role](header)
		except Exception as error:  # noqa: BLE001 - a parser that raises rejects the report; the rehearsal reports why
			reason = f"the node's parser raised: {error}"
		report.checks.append(Check("parser", not reason, f"{reason}; reply: {adapter.failureDetail(attempt.stdout, '')}" if reason else ""))

	def note(self, attempt, report):
		report.cost += costOf(attempt.stdout)
		report.model = report.model or modelSeen(attempt.stdout)


def formatNode(report):
	labels = config.driverValue("driver_rehearsal_llm_labels")
	# nosemgrep: string-concat-in-list — adjacent f-strings intentionally form one display line.
	lines = [f"{report.role}: {labels['pass'] if report.ok else labels['fail']} "
		f"model={report.model or 'none seen'} cost=${report.cost:.4f}"]
	for check in report.checks:
		line = f"  {check.name}: {labels['pass'] if check.ok else labels['fail']}"
		if not check.ok and check.reason:
			line += f" - {check.reason}"
		lines.append(line)
	return lines


def runRehearsal(roles=None, out=print, command=None):
	"""Runs the rehearsal for roles (default: driver_agent_roles) in one scratch repository; prints each node's lines and a
	summary line; returns 0 when every check passes, 1 otherwise. Raises RehearsalError or a git/config error on setup failure."""
	roles = list(roles or config.driverValue("driver_agent_roles"))
	base = os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(), config.driverValue("driver_rehearsal_temp_dir_name"))
	os.makedirs(base, exist_ok=True)
	root = tempfile.mkdtemp(prefix=config.driverValue("driver_rehearsal_llm_temp_prefix"), dir=base)
	reports = []
	try:
		worktree = makeScratchWorktree(os.path.join(root, "scratch"))
		runner, executor = productionRunner(command)
		for role in roles:
			rehearsal = Rehearsal(runner, executor, worktree, run=config.driverValue("driver_rehearsal_llm_run_prefix")
				+ secrets.token_hex(4), plan=config.driverValue("driver_rehearsal_llm_plan_path"),
				branch=config.driverValue("driver_rehearsal_llm_branch"), budgetUsd=config.driverValue("driver_rehearsal_llm_budget_usd"),
				tmpRoot=topic_tmp.tmpRoot())
			report = rehearsal.rehearseRole(role)
			reports.append(report)
			for line in formatNode(report):
				out(line)
	finally:
		shutil.rmtree(root, ignore_errors=True)
	checks = [check for report in reports for check in report.checks]
	failedNodes = sum(1 for report in reports if not report.ok)
	cost = sum(report.cost for report in reports)
	out(f"summary: {sum(check.ok for check in checks)} of {len(checks)} checks pass; {failedNodes} node(s) fail; "
		f"cost ${cost:.4f}")
	return 0 if failedNodes == 0 else 1


def main(argv=None):
	argv = sys.argv[1:] if argv is None else argv
	codes = config.exitCodeMap("driver_rehearsal_exit_codes")
	try:
		code = runRehearsal(argv or None)
	except (RehearsalError, adapter.RolePromptError, config.ConfigError, git.GitError, subprocess.CalledProcessError,
			OSError) as error:
		print(f"llm rehearsal error: {error}", file=sys.stderr)
		return codes["error"]
	return codes["match"] if code == 0 else codes["mismatch"]


if __name__ == "__main__":
	sys.exit(main())
