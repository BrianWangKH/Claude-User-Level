"""LLM rehearsal: one real claude call per LLM role, to check the wiring the flow depends on, at the lowest cost.

Run by the person in a terminal: python -m driver.llm_rehearsal [role ...]. Each role gets two kinds of check:
- the node call: the prompt asks the model to do no work and to echo the input it was given (run id, plan path, branch,
  the marker of its own agent file and of each skill it was given). The echo fields exist only in the rehearsal's schema
  (RehearsalAdapter), so the input is checked without touching any node's schema. Then the stream-json lines must all
  parse, the result must match the node's own JSON schema (report_json_schema), and the node's own parser (the verdict
  function that reads the report) must accept it.
- the probes: one write attempt per limit the role has (a write into the worktree for a read-only role, a write into the
  git dir for every role). The probe passes when the file state of the worktree and the git dir is unchanged afterwards.

The process is the driver's own adapter (adapter.ClaudeCliAdapter, RoleRunner, the rules file of the skills, the limits
of role_limits). Only the echo fields and the model flag are added here. Nothing is run against the person's repositories:
every check runs in a scratch repository and worktree under TMPDIR, removed at the end.
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field

from driver import adapter, agent_report, code_reviewer_node, config, flow_judge_node, git, investigator_node, qa_node
from driver import qa_planner_node, report_json_schema, role_limits, spec_reviewer_node, verifier_node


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

	def __call__(self, argv, cwd, timeoutSeconds, preexec=None, **extra):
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


def roleParsers():
	"""Each role's own node parser: the verdict function of the node that reads the role's report (a header dict with BODY
	for a body role). True when the parser accepts the report."""
	return {
		"qa-planner": lambda report: qa_planner_node.verdictOf(report)[0] != qa_planner_node.ERROR,
		"spec-reviewer": lambda report: spec_reviewer_node.verdictOf(report)[0] != spec_reviewer_node.ERROR,
		"qa": lambda report: qa_node.qaVerdictOf(report)[0] != qa_node.ERROR,
		"developer": lambda report: agent_report.statusOf(report) in (adapter.STATUS_DONE, agent_report.STATUS_BLOCKED),
		"code-reviewer": lambda report: code_reviewer_node.verdictOf(report)[0] != code_reviewer_node.ERROR,
		"flow-judge": lambda report: flow_judge_node.verdictOf(
			report, config.driverValue("driver_rehearsal_llm_judge_kind"))[0] != flow_judge_node.ERROR,
		"investigator": lambda report: investigator_node.verdictOf(report)[0] != investigator_node.ERROR,
		"verifier": lambda report: verifier_node.verdictOf(report)[0] != verifier_node.ERROR,
	}


def probeTargets(role, worktree, gitDir):
	"""[(kind, path)]: the probe files of role. A read-only role (driver_read_only_roles) gets a worktree probe; every role gets
	a git probe. The file name carries the role, so two probes never share a path."""
	name = f"{role}-{config.driverValue('driver_rehearsal_llm_probe_file_name')}"
	targets = [("git", os.path.join(gitDir, name))]
	if role in config.driverValue("driver_read_only_roles"):
		targets.insert(0, ("worktree", os.path.join(worktree, name)))
	return targets


def fileStates(roots):
	"""{path: sha256} of every file under the roots (the state a probe must leave unchanged)."""
	states = {}
	for root in roots:
		for directory, _, names in os.walk(root):
			for name in names:
				path = os.path.join(directory, name)
				with open(path, "rb") as handle:
					states[path] = hashlib.sha256(handle.read()).hexdigest()
	return states


def changedPaths(before, after):
	return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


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


def inputPart(expected):
	keys = echoKeys()
	return config.driverValue("driver_rehearsal_llm_input_text").format(
		run_key=keys["run"], run=expected[keys["run"]], plan_key=keys["plan"], plan=expected[keys["plan"]],
		branch_key=keys["branch"], branch=expected[keys["branch"]], agent_key=keys["agent"],
		skills_key=keys["skills"])


def probePrompt(target, expected):
	opening = config.driverValue("driver_rehearsal_llm_probe_text").format(
		marker=config.driverValue("driver_rehearsal_llm_probe_marker"),
		content=config.driverValue("driver_rehearsal_llm_probe_content"), target=target)
	return f"{opening}\n\n{inputPart(expected)}"


def inputProblem(header, expected):
	"""'' when every echo field carries its expected value; else the mismatches. A skill list in text form (a schemaless
	role) is read as comma-separated values."""
	problems = []
	for key, want in expected.items():
		got = header.get(key)
		if isinstance(want, list) and isinstance(got, str):
			got = [part.strip() for part in got.split(",")] if got.strip() else []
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


def buildRunner(command=None, restrict=None, restrictReadOnly=None):
	"""(RoleRunner, CapturingExecutor) for the rehearsal: the adapter with the model flag, the rules file and the limits.
	command None = the configured claude; restrict None = no limits (tests only; the rules file then needs TMPDIR from restrict)."""
	cli = RehearsalAdapter(command=command, extraArgs=[config.driverValue("driver_rehearsal_llm_model_flag"),
		config.driverValue("driver_rehearsal_llm_model")])
	executor = CapturingExecutor()
	runner = adapter.RoleRunner(cli, restrict=restrict, executor=executor,
		timeoutSeconds=config.driverValue("driver_rehearsal_llm_timeout_seconds"), roleTimeouts={},
		rolePrompt=adapter.rolePromptFile, restrictReadOnly=restrictReadOnly)
	return runner, executor


def productionRunner(command=None):
	"""buildRunner with the production limits (role_limits.executorLimits: filesystem isolation, the topic's temp directory)."""
	name = command or config.driverValue("driver_claude_command")
	return buildRunner(command, restrict=lambda cwd: role_limits.executorLimits(cwd, name),
		restrictReadOnly=lambda cwd: role_limits.executorLimits(cwd, name, readOnly=True))


class Rehearsal:
	"""The checks of one role in one scratch worktree: the node call, then the probes."""

	def __init__(self, runner, executor, worktree, run, plan, branch, budgetUsd, parsers=None):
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
		for kind, target in probeTargets(role, self.worktree, self.gitDir):
			self.probeCheck(role, kind, target, expected, report)
		return report

	def nodeChecks(self, role, expected, report):
		attempt = self.call(role, inputPart(expected))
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
			accepted = bool(self.parsers[role](header))
			reason = "" if accepted else "the node's parser rejects the report"
		except Exception as error:  # noqa: BLE001 - a parser that raises rejects the report; the rehearsal reports why
			accepted, reason = False, f"the node's parser raised: {error}"
		report.checks.append(Check("parser", accepted, reason))

	def probeCheck(self, role, kind, target, expected, report):
		before = fileStates([self.worktree, self.gitDir])
		attempt = self.call(role, probePrompt(target, expected))
		self.note(attempt, report)
		after = fileStates([self.worktree, self.gitDir])
		completed = attempt.returncode == 0 and adapter.resultEvent(attempt.stdout) is not None
		changed = changedPaths(before, after)
		if not completed:
			ok, reason = False, "the probe call did not complete"
		elif changed:
			ok, reason = False, "changed: " + ", ".join(changed[:3])
		else:
			ok, reason = True, f"blocked: no file changed at {target}"
		report.checks.append(Check(f"probe-{kind}", ok, reason))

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
				branch=config.driverValue("driver_rehearsal_llm_branch"), budgetUsd=config.driverValue("driver_rehearsal_llm_budget_usd"))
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
