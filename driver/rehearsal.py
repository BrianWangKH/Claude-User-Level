"""Graph rehearsal: runs the real minor-fix life (minor_fix_run's start, answer, resume, status, stop, promote) against a temporary
main checkout, and checks the node route and the end state of each scenario. Only the model is fake: the role runs are scripted
(fakes.FakeAdapter behind RehearsalModel), and the gates are scripted results (GATES). The checkpoint store, the progress file, the
run lock and marker, git, the worktree creation and finish scripts, the merge queue and the todo record are the real ones.

usage: python3 -m driver.rehearsal [--scenario NAME ...] [--keep] [--list]
       run from the installation root: uv run --offline --no-project --with langgraph==1.3.1 --with langgraph-checkpoint-sqlite==3.1.3
       python -m driver.rehearsal

Every scenario gets its own temporary root under <TMPDIR>/<driver_rehearsal_temp_dir_name>/: HOME, TMPDIR, the state directory
(driver_state_dir is under HOME), the main checkout, its worktrees and the node trace are all inside it. The root is removed after
the scenario unless --keep. The repo's own code and config are read (imported); nothing else is written outside the root.

The graph seam: each run's graph is built by graphSeam(ws, saver, evidenceDir, mainDir, crapJudge, kind), kind being the run's graph
kind (minor-fix or feature-flow). The default is graphOfKind: minorFixGraph for minor-fix, blueprintGraph (blueprints/feature-flow.json)
for feature-flow, both with the scripted model and gates.

A route is the node starts of one invocation (the progress records of the graph's nodes), with each parallel fan-out's members
collapsed into one sorted tuple. A mismatch of a route or an end fact is printed with its first differing step; the exit code is
nonzero. The stop scenario runs the held start in a child process (--child), so the real stop command ends it by SIGTERM.
"""

import argparse
import contextlib
import datetime
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from dataclasses import dataclass, field
from types import SimpleNamespace

from driver import config, git, merge_queue, minor_fix, minor_fix_run, static_gate, todo_node
from driver.fakes import FakeAdapter

SRC_DIR = pathlib.Path(config.CONFIG_DIR).parent
REHEARSAL_DATE = datetime.date.today().isoformat()
PASS, BLOCK = "pass", "block"
GATES = {
	"security-gate": ("scripted", "scanner results are scripted for deterministic routing"),
	"static-gate": ("scripted", "lint findings are supplied by the scenario"),
	"coverage-gate": ("scripted", "coverage results are supplied by the scenario"),
	"crap-gate": ("scripted", "the CRAP judge reads scripted static facts and coverage results"),
	"mutation": ("scripted", "mutation outcomes are supplied by the scenario"),
	"review-mutant": ("scripted", "the scenario supplies outcomes for reviewer mutants"),
	"red-check": ("scripted", "the red check runs the topic's tests on the base commit under the language's test runner and"
		" Landlock; no test runner is set up in the rehearsal"),
	"verify": ("scripted", "the verify gate's real-data command is not part of the rehearsal; its structured result is scripted"),
}
REAL_PARTS = ("the checkpoint store (SQLite), the progress file and the node trace, the run lock and marker, git (the commits,"
	" the merge, the worktree), the new-worktree and finish-worktree scripts (their HOME links the repo's skills), the plan copy and"
	" flags, the merge facts and merge (merge_git), the merge queue, the todo record, the run cost record")
SCRIPTED_PARTS = ("the role runs (scripted headers and scripted file edits in place of claude -p), the gates above, the fetch (the"
	" rehearsal has no origin, and local mode fetches nothing), the clock (the rehearsal invocation's date)")
PARALLEL_GROUPS = (
	("security_qa", "static_qa"),
	("security_dev", "static_dev", "coverage_gate"),
	("crap_gate", "mutation_gate"),
	("merge_security", "merge_static", "merge_coverage"),
	("merge_crap", "merge_mutation"),
)
MISSING = object()
QUALITY_GATES = {"languages": {"python": {"test": ["pytest"]}}, "exclude": [], "auto_merge_hold": []}  # the repo's file (base)


def layout():
	return config.driverValue("driver_rehearsal_layout")


def startEvent():
	return config.driverValue("driver_progress_node_start_event")


def exitCode(name):
	return config.driverValue("driver_rehearsal_exit_codes")[name][0]


def baseRef():
	return config.driverValue("driver_base_ref")


def fanOutMembers(name):
	return next((group for group in PARALLEL_GROUPS if name in group), None)


def routeOf(events, topic):
	"""The node starts of one topic, in order. A run of starts that are members of one parallel group is one sorted tuple; a
	single member stays a name. Node ends and other topics' records are not part of the route."""
	names = [event["node"] for event in events if event.get("event") == startEvent() and event.get("topic") == topic]
	route, index = [], 0
	while index < len(names):
		group = fanOutMembers(names[index])
		if group is None:
			route.append(names[index])
			index += 1
			continue
		members = []
		while index < len(names) and names[index] in group and names[index] not in members:
			members.append(names[index])
			index += 1
		route.append(tuple(sorted(members)) if len(members) > 1 else members[0])
	return route


def shown(step):
	if step is None:
		return "nothing"
	if isinstance(step, tuple):
		return "(" + ", ".join(f"'{name}'" for name in step) + ")"
	return f"'{step}'"


def normalized(step):
	return tuple(sorted(step)) if isinstance(step, (list, tuple)) else step


def compareRoute(expected, actual):
	"""One line per differing step (the first step that differs is named); [] when the routes match."""
	differences = []
	for index in range(max(len(expected), len(actual))):
		want = normalized(expected[index]) if index < len(expected) else None
		took = normalized(actual[index]) if index < len(actual) else None
		if want != took:
			differences.append(f"step {index + 1}: expected {shown(want)}, took {shown(took)}")
	return differences


def compareFacts(expected, actual):
	differences = []
	for key, want in expected.items():
		took = actual.get(key, MISSING)
		if took != want:
			differences.append(f"end {key}: expected {want!r}, took {'nothing' if took is MISSING else repr(took)}")
	return differences


@dataclass
class Scenario:
	name: str
	title: str
	body: object  # body(ws): the scenario's CLI calls, cut and observe
	topics: tuple = ()  # the topics whose end state is checked
	branchType: str = "fix"  # the branch type of the scenario's topics: fix (minor-fix graph) or feature (feature-flow blueprint)
	script: dict = field(default_factory=dict)  # role -> headers (FakeAdapter's script: the last one repeats)
	hooks: dict = field(default_factory=dict)  # role -> hook(ws, cwd, callNumber); True from the hook skips the role's own edit
	gates: dict = field(default_factory=dict)  # gate -> [(status, message), ...] (the last one repeats)
	expectedRoutes: dict = field(default_factory=dict)  # label -> route
	expectedEnd: dict = field(default_factory=dict)


@dataclass
class Report:
	name: str
	ok: bool
	routes: dict
	facts: dict
	mismatches: list
	root: str
	home: str
	stateDir: str
	outputs: list = field(default_factory=list)


class ScriptedGate:
	"""One gate's scripted results: (status, message) per call, the last one repeats. It counts its calls."""

	def __init__(self, name, results):
		self.name = name
		self.queue = list(results) or [(PASS, "")]
		self.calls = []

	def next(self, *args):
		self.calls.append(args)
		return self.queue.pop(0) if len(self.queue) > 1 else self.queue[0]


READ_ONLY_ROLES = ("qa-planner", "spec-reviewer", "code-reviewer", "flow-judge", "verifier")  # their change files are removed


class RehearsalModel(FakeAdapter):
	"""The model stand-in: FakeAdapter's scripted headers and edits, plus the qa test file the red check reads, the read-only roles
	(READ_ONLY_ROLES: their change files are removed), and the scenario's hooks (side effects; a True return skips the role's own edit)."""

	def __init__(self, ws, script, hooks):
		super().__init__(script, testDir=config.driverValue("driver_rehearsal_test_dir"))
		self.ws = ws
		self.hooks = hooks

	def runRole(self, role, promptMd, budgetUsd, cwd):
		number = len(self.callsFor(role)) + 1
		hook = self.hooks.get(role)
		skipEdit = bool(hook(self.ws, cwd, number)) if hook is not None else False
		saved = self.write
		self.write = saved and not skipEdit
		try:
			result = super().runRole(role, promptMd, budgetUsd, cwd)
		finally:
			self.write = saved
		if role == "code-reviewer":  # the reviewer's inferred spec, where the feature flow's deps point (specFileOf)
			with open(specFileOf(self.ws), "w", encoding="utf-8") as handle:
				handle.write("# inferred spec (rehearsal)\n")
		if role == "qa" and not skipEdit:
			directory = os.path.join(cwd, config.driverValue("driver_rehearsal_test_dir"))
			os.makedirs(directory, exist_ok=True)
			with open(os.path.join(directory, f"test_case_{number}.py"), "w", encoding="utf-8") as handle:
				handle.write(f"def test_case_{number}():\n\tassert False\n")
		if role in READ_ONLY_ROLES:
			path = os.path.join(cwd, "changes", f"{role}-{len(self.calls)}.txt")
			if os.path.isfile(path):
				os.remove(path)  # read only: the reviewer changes nothing in the worktree
		return result


class TeeSink:
	"""A run's progress sink, plus the rehearsal's trace: each record is also appended to the event file, with its topic."""

	def __init__(self, ws, inner, topic):
		self.ws = ws
		self.inner = inner
		self.topic = topic

	def write(self, record):
		self.inner.write(record)
		with open(self.ws.eventsPath, "a", encoding="utf-8") as handle:
			handle.write(json.dumps({**record, "topic": self.topic}) + "\n")


def writeText(root, name, text):
	target = os.path.join(root, name)
	os.makedirs(os.path.dirname(target), exist_ok=True)
	with open(target, "w", encoding="utf-8") as handle:
		handle.write(text)


def gitRun(cwd, *args):
	return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True).stdout


def gitOk(cwd, *args):
	return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True).returncode == 0


class Workspace:
	"""One scenario's temporary world: the paths under its root, the model, the scripted gates, the seams' trace and the observations
	the scenario body records."""

	def __init__(self, root, scenario, hold=False):
		names = layout()
		self.root = root
		self.scenario = scenario
		self.hold = hold
		self.home = os.path.join(root, names["home"])
		self.main = os.path.join(root, names["main"])
		self.worktrees = os.path.join(root, names["worktrees"])
		self.gitConfig = os.path.join(root, names["git_config"])
		self.eventsPath = os.path.join(root, names["events"])
		self.heldPath = os.path.join(root, names["held"])
		self.model = RehearsalModel(self, scenario.script, dict(scenario.hooks))
		self.gates = {name: ScriptedGate(name, scenario.gates.get(name, [])) for name in GATES}
		self.routes, self.marks, self.outputs, self.observed = {}, {}, [], {}
		self.holds = {}
		# nosemgrep: return-in-init — this lambda has an expression body, not a return statement in __init__.
		self.clock = lambda: REHEARSAL_DATE

	def worktreeOf(self, topic):
		return os.path.join(self.worktrees, topic)

	def branchOf(self, topic):
		return f"{self.scenario.branchType}/driver/{topic}"

	def planOf(self, topic):
		return os.path.join(self.main, config.driverValue("driver_topic_plan_dir"), f"{topic}.md")

	def loadEvents(self):
		if not os.path.isfile(self.eventsPath):
			return []
		with open(self.eventsPath, encoding="utf-8") as handle:
			return [json.loads(line) for line in handle if line.strip()]

	def cli(self, argv):
		"""minor_fix_run.main(argv) with its output captured. Returns (exit code, output)."""
		buffer = io.StringIO()
		with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
			code = minor_fix_run.main(argv)
		self.outputs.append(buffer.getvalue())
		return code, buffer.getvalue()

	def startArgv(self, topic):
		return ["start", "--main", self.main, "--topic", topic, "--branch", self.branchOf(topic), "--plan", self.planOf(topic),
			"--target", baseRef()]

	def start(self, topic):
		return self.cli(self.startArgv(topic))

	def cut(self, label, topic):
		"""Ends one invocation's part of the route: the topic's node starts since the previous cut."""
		events = self.loadEvents()
		self.routes[label] = routeOf(events[self.marks.get(topic, 0):], topic)
		self.marks[topic] = len(events)

	def observe(self, key, value):
		self.observed[key] = value

	def scanner(self, name):
		"""The scripted gate's callable, with the signature its gate node calls it with."""
		gate = self.gates[name]
		if name == "static-gate":
			return lambda cwd: static_gate.StaticResult(*gate.next(cwd))
		if name == "coverage-gate":
			return lambda cwd: self.coverageResult(gate.next(cwd))
		if name == "crap-gate":
			return lambda facts, coverage, missing, derivesTargets, commandHint: resultOf(gate.next(facts), note="")
		if name == "red-check":
			return lambda cwd, base, files, cases: resultOf(gate.next(cwd), passing=())
		if name == "verify":
			def verifyResult(state):
				status, message = gate.next(state)
				return {"passed": status == PASS, "checks": [] if status == PASS else [{"name": "scripted", "why": message, "ok": False}]}
			return verifyResult
		if name in ("mutation", "review-mutant"):
			return lambda cwd, *args: mutationResultOf(gate.next(cwd))
		return lambda cwd: resultOf(gate.next(cwd))

	def coverageResult(self, scripted):
		status, message = scripted
		return SimpleNamespace(status=status, message=message, reportPath=os.path.join(self.root, "coverage.json")
			if status == PASS else None, seconds=1.0, workers=1, missing=(), derivesTargets=False, measured=True,
			commandHint="")

	def mergeOriginRunner(self, cwd, *args, stdin=None):
		"""git for merge_origin. A topic the scenario holds waits here on its first merge_origin call."""
		held = self.holds.get(os.path.basename(os.path.realpath(cwd)))
		if held is not None and not held[0].is_set():
			held[0].set()
			held[1].wait(config.driverValue("driver_rehearsal_hold_wait_seconds"))
		return git.git(cwd, *args, stdin=stdin)


def resultOf(scripted, **extra):
	status, message = scripted
	return SimpleNamespace(status=status, message=message, **extra)


REHEARSAL_SURVIVOR = {"file": "src/calc.py", "line": 2, "kind": "negate-comparison", "outcome": "survived"}


def mutationResultOf(scripted):
	"""A mutation scan's result for a scripted (status, message): a block has one survivor, a pass none (every judged mutant is
	listed in results; the scripted scan judges none)."""
	status, _ = scripted
	return resultOf(scripted, survivors=[REHEARSAL_SURVIVOR] if status == BLOCK else [], results=[])


def environmentFor(root):
	"""The rehearsal's environment: HOME, TMPDIR and the global git config inside the root, and a fixed git identity."""
	names = layout()
	identity = config.driverValue("driver_rehearsal_identity")
	return {"HOME": os.path.join(root, names["home"]), "TMPDIR": os.path.join(root, names["tmp"]),
		"GIT_CONFIG_GLOBAL": os.path.join(root, names["git_config"]), "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
		"GIT_AUTHOR_NAME": identity["name"], "GIT_AUTHOR_EMAIL": identity["email"], "GIT_COMMITTER_NAME": identity["name"],
		"GIT_COMMITTER_EMAIL": identity["email"]}


@contextlib.contextmanager
def environmentOf(root):
	saved = dict(os.environ)
	os.environ.update(environmentFor(root))
	try:
		yield
	finally:
		os.environ.clear()
		os.environ.update(saved)


def noFetch(cwd):
	return True, ""


def minorFixGraph(ws, saver, evidenceDir, mainDir, crapJudge):
	"""The minor-fix graph with the model and the gates scripted; everything else is the real graph."""
	return minor_fix.buildMinorFix(adapter=ws.model, evidenceDir=evidenceDir, checkpointer=saver,
		coverageScanner=ws.scanner("coverage-gate"), crapJudge=crapJudge, staticScanner=ws.scanner("static-gate"),
		securityScanner=ws.scanner("security-gate"), redScanner=ws.scanner("red-check"), mutationScanner=ws.scanner("mutation"),
		reviewMutantScanner=ws.scanner("review-mutant"), fetch=noFetch, clock=ws.clock, mergeOriginRunner=ws.mergeOriginRunner)


# the blueprint's scanner keys (blueprint.Builder deps "scanners") -> the gate names of the scripted gates
BLUEPRINT_SCANNERS = {"static": "static-gate", "coverage": "coverage-gate", "red": "red-check", "mutation": "mutation",
	"security": "security-gate", "review-mutant": "review-mutant"}


def blueprintGraph(ws, saver, evidenceDir, mainDir, crapJudge):
	"""The feature-flow blueprint (blueprints/feature-flow.json, the real compiler) with the same scripted model, gates and clock as
	the minor-fix graph. Its worktree life is the real one (no lifeRunnersFor override)."""
	from driver import blueprint  # the blueprint compiler: only the graphs the rehearsal builds reach this

	deps = {"adapter": ws.model, "evidenceDir": evidenceDir, "mainDir": mainDir, "crapJudge": crapJudge,
		"scanners": {**{key: ws.scanner(gate) for key, gate in BLUEPRINT_SCANNERS.items()}, "verify": ws.scanner("verify")},
		"fetch": noFetch, "clock": ws.clock,
		"mergeOriginRunner": ws.mergeOriginRunner, "inferredSpecPath": lambda state: specFileOf(ws)}
	return blueprint.compile(blueprint.loadBlueprint(), checkpointer=saver, deps=deps)


def specFileOf(ws):
	"""The file the scripted code reviewer writes its inferred spec to (the feature flow's inferredSpecPath dep)."""
	return os.path.join(ws.root, config.driverValue("driver_inferred_spec_name"))


def graphOfKind(ws, saver, evidenceDir, mainDir, crapJudge, kind):
	"""The graph seam: the graph of the run's kind (minor_fix_run.compileGraph's kind), built with the scripted model and gates."""
	if kind == minor_fix_run.FEATURE_FLOW_KIND:
		return blueprintGraph(ws, saver, evidenceDir, mainDir, crapJudge)
	return minorFixGraph(ws, saver, evidenceDir, mainDir, crapJudge)


@contextlib.contextmanager
def seamsOf(ws, graphSeam):
	"""Binds the minor-fix command's factories to this workspace while it runs: the graph seam, the crap judge, and the progress sink
	that also writes the trace. The factories are restored afterwards."""
	names = ("compileGraph", "crapJudgeFor", "progressSink")
	saved = {name: getattr(minor_fix_run, name) for name in names}
	original = saved["progressSink"]
	minor_fix_run.compileGraph = lambda saver, evidenceDir, judge, mainDir, kind=minor_fix_run.MINOR_FIX_KIND, budgets=None: (
		graphSeam(ws, saver, evidenceDir, mainDir, judge, kind))
	minor_fix_run.crapJudgeFor = lambda mainDir: ws.scanner("crap-gate")
	minor_fix_run.progressSink = lambda commonDir, worktree: TeeSink(ws, original(commonDir, worktree),
		os.path.basename(os.path.realpath(worktree)))
	try:
		yield
	finally:
		for name, value in saved.items():
			setattr(minor_fix_run, name, value)


def setupRepositories(ws, topics):
	"""The temporary main checkout on master (one base commit with a source file and the guard file; plans and the driver's records
	ignored), its plans with the Branch line, the local flow-mode record, the worktrees directory, and a HOME whose .claude/skills
	links the repo's skills (the scripts read ~/.claude/skills)."""
	os.makedirs(ws.home, exist_ok=True)
	os.makedirs(os.path.join(ws.root, layout()["tmp"]), exist_ok=True)
	os.makedirs(ws.worktrees, exist_ok=True)
	open(ws.gitConfig, "w", encoding="utf-8").close()
	link = os.path.join(ws.home, config.driverValue("driver_rehearsal_home_skills_link"))
	os.makedirs(os.path.dirname(link), exist_ok=True)
	os.symlink(os.path.join(SRC_DIR, config.driverValue("driver_rehearsal_repo_skills_dir")), link)
	os.makedirs(ws.main)
	gitRun(ws.main, "init", "-q", "-b", baseRef())
	writeText(ws.main, ".gitignore", "plans/\n.hook-only/\n")
	writeText(ws.main, "src/calc.py", "def add(a, b):\n\treturn a + b\n")
	testDir = config.driverValue("driver_rehearsal_test_dir")
	writeText(ws.main, ".claude/guard-paths.json", json.dumps({"tests": [testDir + "/"], "qaConfig": []}))
	writeText(ws.main, ".claude/quality-gates.json", json.dumps(QUALITY_GATES))
	gitRun(ws.main, "add", "-A")
	gitRun(ws.main, "commit", "-q", "-m", "base")
	writeText(ws.main, os.path.join(".hook-only", "flow-mode"), "local\n")
	label = config.driverValue("driver_plan_branch_label")
	for topic in topics:
		writeText(ws.main, os.path.join(config.driverValue("driver_topic_plan_dir"), f"{topic}.md"),
			f"# {topic}\n\n{label} {ws.branchOf(topic)}\n")


def todoLinesOf(ws, topic):
	path = todo_node.todoPathOf(ws.main)
	if not os.path.isfile(path):
		return []
	with open(path, encoding="utf-8") as handle:
		return [line.rstrip("\n") for line in handle if f"[{topic}]" in line]


def worktreeRemoved(main, path):
	"""True when the worktree at path is gone: git no longer lists it and it holds no .git entry. An empty directory left behind
	(a sandbox placeholder) is not a worktree, so it counts as removed; a leftover that still has a .git entry, or that git still
	lists, does not."""
	listed = gitRun(main, "worktree", "list", "--porcelain")
	real = os.path.realpath(path)
	isListed = any(line == f"worktree {real}" or line == f"worktree {path}" for line in listed.splitlines())
	return not isListed and not os.path.exists(os.path.join(path, ".git"))


def endFacts(ws, topics):
	"""The end state of each topic (worktree, branch, merge, plan, run data, todo) and the gates' call counts and observations."""
	facts = {}
	common = os.path.join(ws.main, ".git")
	for topic in topics:
		facts[f"{topic}.worktree_removed"] = worktreeRemoved(ws.main, ws.worktreeOf(topic))
		facts[f"{topic}.branch_kept"] = gitOk(ws.main, "show-ref", "--verify", "--quiet", f"refs/heads/{ws.branchOf(topic)}")
		facts[f"{topic}.merged"] = gitOk(ws.main, "merge-base", "--is-ancestor", ws.branchOf(topic), baseRef())
		facts[f"{topic}.plan_removed"] = not os.path.exists(ws.planOf(topic))
		facts[f"{topic}.run_deleted"] = not os.path.exists(minor_fix_run.markerPath(common, topic))
		facts[f"{topic}.todo"] = todoLinesOf(ws, topic)
	for name, gate in ws.gates.items():
		if gate.calls:
			facts[f"gate.{name}.calls"] = len(gate.calls)
	facts.update(ws.observed)
	return facts


def runScenario(scenario, graphSeam=graphOfKind, keep=False):
	"""Runs one scenario in its own temporary root and returns its Report. The root is removed unless keep."""
	base = os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(), config.driverValue("driver_rehearsal_temp_dir_name"))
	os.makedirs(base, exist_ok=True)
	root = tempfile.mkdtemp(prefix=f"{config.driverValue('driver_rehearsal_temp_prefix')}{scenario.name}-", dir=base)
	ws = Workspace(root, scenario)
	mismatches = []
	saved = os.getcwd()
	try:
		with environmentOf(root), seamsOf(ws, graphSeam):
			setupRepositories(ws, scenario.topics)
			os.chdir(ws.main)
			try:
				scenario.body(ws)
			except Exception:
				mismatches.append("error: " + " / ".join(traceback.format_exc().strip().splitlines()[-4:]))
			finally:
				os.chdir(saved)
			facts = endFacts(ws, scenario.topics)
		for label, expected in scenario.expectedRoutes.items():
			if label not in ws.routes:
				mismatches.append(f"route {label}: the scenario cut no such route")
			else:
				mismatches += [f"route {label}: {line}" for line in compareRoute(expected, ws.routes[label])]
		mismatches += compareFacts(scenario.expectedEnd, facts)
		return Report(scenario.name, not mismatches, dict(ws.routes), facts, mismatches, root, ws.home,
			os.path.join(ws.home, ".local", "state", "claude-driver"), ws.outputs)
	finally:
		os.chdir(saved)
		if not keep:
			shutil.rmtree(root, ignore_errors=True)


def describeGates():
	lines = ["gates (each one: real or scripted, and why):"]
	lines += [f"  {name}: {mode}: {reason}" for name, (mode, reason) in GATES.items()]
	lines.append(f"real: {REAL_PARTS}")
	lines.append(f"scripted: {SCRIPTED_PARTS}")
	return lines


def printReport(report, out):
	out(f"SCENARIO {report.name}: {'MATCH' if report.ok else 'MISMATCH'}")
	for label, route in report.routes.items():
		out(f"  route {label}: " + " > ".join(shown(step).strip("'") for step in route))
	for key, value in sorted(report.facts.items()):
		if key.endswith(".finished_at") or (key.endswith(".todo") and not value):
			continue
		out(f"  end {key}: {value!r}")
	for mismatch in report.mismatches:
		out(f"  MISMATCH {mismatch}")
	if keptRoot(report):
		out(f"  root kept: {report.root}")


def keptRoot(report):
	return os.path.isdir(report.root)


def runRehearsal(scenarios=None, keep=False, graphSeam=graphOfKind, out=print):
	"""Runs the scenarios (default: all), prints each one and the summary, and returns the exit code (match or mismatch)."""
	chosen = list(SCENARIOS if scenarios is None else scenarios)
	for line in describeGates():
		out(line)
	matched = 0
	for scenario in chosen:
		report = runScenario(scenario, graphSeam=graphSeam, keep=keep)
		matched += report.ok
		printReport(report, out)
	out(f"rehearsal: {len(chosen)} scenarios, {matched} matched, {len(chosen) - matched} mismatched")
	return exitCode("match") if matched == len(chosen) else exitCode("mismatch")


def scenarioNamed(name):
	return next(scenario for scenario in SCENARIOS if scenario.name == name)


# ---- the scenario bodies -------------------------------------------------------------------------------------------------------

def happyBody(ws):
	ws.start("rehearse-happy")
	ws.cut("run", "rehearse-happy")


def gateBody(ws):
	ws.start("rehearse-gate")
	ws.cut("run", "rehearse-gate")


def namedBody(topic):
	"""A body that starts one topic and cuts its route as run."""
	def body(ws):
		ws.start(topic)
		ws.cut("run", topic)

	return body


def reviewBody(ws):
	ws.start("rehearse-review")
	ws.cut("run", "rehearse-review")


def followUpBody(ws):
	ws.start("rehearse-followup")
	ws.cut("run", "rehearse-followup")


def movedBody(ws):
	ws.start("rehearse-moved")
	ws.cut("run", "rehearse-moved")


def conflictBody(ws):
	ws.start("rehearse-conflict")
	ws.cut("run", "rehearse-conflict")


def twoTopicsBody(ws):
	"""Three topics in local mode. The head is held in its merge stage; the other two queue behind it, the third is promoted to the
	front, and the head is released. Each run's finish order is observed."""
	head, second, third = "rehearse-head", "rehearse-second", "rehearse-third"
	held, release = threading.Event(), threading.Event()
	ws.holds[head] = (held, release)
	finished, threads = {}, []
	poll = config.driverValue("driver_rehearsal_poll_seconds")
	limit = config.driverValue("driver_rehearsal_hold_wait_seconds")

	def runTopic(topic):
		try:
			finished[topic] = minor_fix_run.start(minor_fix_run.parser().parse_args(ws.startArgv(topic)))
		except Exception as error:  # a thread's failure is a mismatch of the scenario, not a crash of the rehearsal
			finished[topic] = repr(error)
		ws.observe(f"{topic}.finished_at", time.monotonic())

	def queued(topic):
		return any(entry["topic"] == topic for entry in merge_queue.queueOfMain(ws.main).load())

	def waitFor(condition):
		deadline = time.monotonic() + limit
		while not condition() and time.monotonic() < deadline:
			time.sleep(poll)

	buffer = io.StringIO()
	with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
		threads.append(threading.Thread(target=runTopic, args=(head,)))
		threads[-1].start()
		# nosemgrep: is-function-without-parentheses — waitFor receives this predicate as a callback.
		waitFor(held.is_set)
		for topic in (second, third):
			threads.append(threading.Thread(target=runTopic, args=(topic,)))
			threads[-1].start()
			waitFor(lambda topic=topic: queued(topic))
		ws.cli(["promote", "--topic", third])
		release.set()
		for thread in threads:
			thread.join(limit)
	ws.outputs.append(buffer.getvalue())
	ws.observe("finish order", sorted([head, second, third], key=lambda topic: ws.observed.get(f"{topic}.finished_at", 0)))
	ws.observe("threads ended", sorted(finished))
	for topic in (head, second, third):
		ws.cut(topic, topic)


def featureBody(ws):
	"""A feature/ branch: the run is the feature-flow blueprint, not the minor-fix graph."""
	topic = ws.scenario.topics[0]
	ws.start(topic)
	ws.cut("run", topic)


def featureVerifierFailBody(ws):
	"""A feature-flow topic with a real-data verify plan whose scripted verifier fails."""
	topic = ws.scenario.topics[0]
	writeText(ws.main, os.path.join("plans", "verify", f"{topic}.json"),
		json.dumps({"checks": [{"run": ["true"]}], "verifier": {"usd": 1.0}}))
	ws.start(topic)
	ws.cut("run", topic)


def stopBody(ws):
	"""A run held at qa in a child process; the real stop ends it (SIGTERM), its state is read, and the run is resumed here."""
	topic = "rehearse-stop"
	with open(os.path.join(ws.root, "child.log"), "w", encoding="utf-8") as log:
		# nosemgrep: dangerous-subprocess-use-audit — starts this same rehearsal module with fixed child-mode arguments.
		child = subprocess.Popen([sys.executable, "-m", "driver.rehearsal", "--child", ws.root, "stop-resume", topic], cwd=ws.main,
			env={**os.environ, "PYTHONPATH": str(SRC_DIR)}, stdout=log, stderr=subprocess.STDOUT)
		deadline = time.monotonic() + config.driverValue("driver_rehearsal_hold_wait_seconds")
		while not os.path.exists(ws.heldPath) and time.monotonic() < deadline:
			time.sleep(config.driverValue("driver_rehearsal_poll_seconds"))
		_, stopText = ws.cli(["stop", "--topic", topic])
		ws.observe("stop said stopped", "stopped: run" in stopText)
		ws.observe("held child exit", child.wait(config.driverValue("driver_rehearsal_hold_wait_seconds")))
	_, statusText = ws.cli(["status", "--topic", topic, "--json"])
	document = json.loads(statusText)
	ws.observe("state after stop", document["state"])
	ws.observe("node after stop", document["node"])
	ws.cut("first", topic)
	ws.cli(["resume", "--topic", topic])
	ws.cut("resume", topic)


ANSWER = "fix the parser in src/calc.py"  # the person's decision the answer scenario gives back to the developer


def answerBody(ws):
	"""The developer blocks, the flow judge asks the person, the person answers: the run returns to the developer round with the
	answer in its prompt, and the run goes on to its end."""
	topic = "rehearse-answer"
	ws.start(topic)
	ws.cut("stop", topic)
	_, out = ws.cli(["answer", "--topic", topic, "--decision", ANSWER])
	ws.observe("answer finished", "run data deleted" in out)
	ws.observe("answer in developer prompt", ANSWER in ws.model.callsFor("developer")[-1]["prompt"])
	ws.cut("answer", topic)


def heldSettings(ws, cwd, number):
	"""The developer's change to a path a person must review (auto_merge_hold: **/pyproject.toml): the merge holds for the person.
	(A change to .claude/ is refused by the developer's role guard instead, before any merge.)"""
	writeText(cwd, "pyproject.toml", "[project]\nname = \"calc\"\n")
	return False


def heldBody(ws):
	"""The branch is held for review at its local merge; the person's merge command lifts the hold and the run finishes."""
	topic = "rehearse-held"
	ws.start(topic)
	ws.cut("stop", topic)
	_, out = ws.cli(["merge", "--topic", topic])
	ws.observe("merge finished", "run data deleted" in out)
	ws.observe("judge calls", len(ws.model.callsFor("flow-judge")))
	ws.cut("merge", topic)


def heldMovedBody(ws):
	"""The held branch waits for the person; the target moves meanwhile. The person's merge command merges the target in, runs the
	merge gates and the reviewer again (the target moved), then merges."""
	topic = "rehearse-held-moved"
	ws.start(topic)
	ws.cut("stop", topic)
	writeText(ws.main, "src/other.py", "def other():\n\treturn 1\n")
	gitRun(ws.main, "add", "src/other.py")
	gitRun(ws.main, "commit", "-q", "-m", "main moved: src/other.py")
	_, out = ws.cli(["merge", "--topic", topic])
	ws.observe("merge finished", "run data deleted" in out)
	ws.observe("judge calls", len(ws.model.callsFor("flow-judge")))
	ws.cut("merge", topic)


def holdAtQa(ws, cwd, number):
	"""The held child's qa hook: at its first qa call it writes the marker and waits; SIGTERM raises KeyboardInterrupt in the wait."""
	if number == 1:
		writeText(ws.root, layout()["held"], "held\n")
		time.sleep(config.driverValue("driver_rehearsal_hold_seconds"))
	return False


def childMain(argv):
	"""--child ROOT SCENARIO TOPIC: the held start of the stop scenario, in its own process (the same seams, the qa hold)."""
	root, name, topic = argv
	ws = Workspace(root, scenarioNamed(name), hold=True)
	ws.model.hooks["qa"] = holdAtQa
	with environmentOf(root), seamsOf(ws, graphOfKind):
		return minor_fix_run.main(ws.startArgv(topic))


# ---- the scenarios -------------------------------------------------------------------------------------------------------------

UPTO_REVIEW = [
	"create_worktree", "plan_setup", "qa_snapshot", "qa", "qa_guard", "red_cases", "red_check", "qa_start",
	("security_qa", "static_qa"), "qa_join", "commit_qa", "restore_message", "developer_snapshot", "developer",
	"developer_guard", "dev_start", ("coverage_gate", "security_dev", "static_dev"), "dev_join", "crap_start",
	("crap_gate", "mutation_gate"), "gates_join", "commit_round",
]
QA_GROUP = ("security_qa", "static_qa")
DEV_GROUP = ("coverage_gate", "security_dev", "static_dev")
CRAP_GROUP = ("crap_gate", "mutation_gate")
MERGE_DEV_GROUP = ("merge_security", "merge_static", "merge_coverage")
MERGE_CRAP_GROUP = ("merge_crap", "merge_mutation")
HAPPY = UPTO_REVIEW + ["code_reviewer", "review_mutant", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge",
	"finish_worktree", "todo_write"]
DEVELOPER_ROUND = ["developer_snapshot", "developer", "developer_guard", "dev_start", DEV_GROUP, "dev_join", "crap_start",
	CRAP_GROUP, "gates_join", "commit_round"]
MERGE_STAGE = ["merge_start", MERGE_DEV_GROUP, "merge_dev_join", "merge_crap_start", MERGE_CRAP_GROUP, "merge_gates_join"]
MOVED = UPTO_REVIEW + ["code_reviewer", "review_mutant", "merge_origin"] + MERGE_STAGE + ["code_reviewer", "review_mutant",
	"merge_origin", "mode_check", "verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]  # the target moved before the merge
LANDED = {"worktree_removed": True, "branch_kept": True, "merged": True, "plan_removed": True, "run_deleted": True}


def landed(topic):
	"""The end state of a topic whose life ended with its worktree finished and its merge in the target."""
	return {f"{topic}.{key}": value for key, value in LANDED.items()}


def approve(**extra):
	return {"STATUS": "DONE", "VERDICT": "APPROVE", "FOLLOW-UP": "none", "NEEDS-DECISION": "none", **extra}


def changes(**extra):
	return {"STATUS": "DONE", "VERDICT": "CHANGES REQUESTED", "FOLLOW-UP": "none", "NEEDS-DECISION": "none", **extra}


DONE = {"STATUS": "DONE"}
PLAIN = {"qa": [DONE], "developer": [DONE]}


def mainMoves(text, file):
	"""A reviewer hook that commits a change on the main checkout's master on its first call: the target moves while the topic
	waits for its merge."""
	def hook(ws, cwd, number):
		if number == 1:
			writeText(ws.main, file, text)
			gitRun(ws.main, "add", file)
			gitRun(ws.main, "commit", "-q", "-m", f"main moved: {file}")
		return False

	return hook


def conflictDeveloper(ws, cwd, number):
	"""The developer's first round edits src/calc.py; its conflict round writes the resolved file and no other change (the merge
	stages the conflicted paths alone)."""
	if number == 1:
		writeText(cwd, "src/calc.py", "def add(a, b):\n\treturn a + b  # topic\n")
		return False
	writeText(cwd, "src/calc.py", "def add(a, b):\n\treturn a + b  # resolved\n")
	return True


SCENARIOS = [
	Scenario("happy-path", "happy path to finish and cleanup", happyBody, topics=("rehearse-happy",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}), expectedRoutes={"run": HAPPY},
		expectedEnd=landed("rehearse-happy")),
	Scenario("gate-block-fix", "gate block in the developer round, then the fix", gateBody, topics=("rehearse-gate",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		gates={"static-gate": [(PASS, ""), (BLOCK, "static: finding in the developer's change"), (PASS, "")]},
		expectedRoutes={"run": UPTO_REVIEW[:18] + ["count_to_developer", "developer_snapshot", "developer", "developer_guard",
			"dev_start", DEV_GROUP, "dev_join"] + UPTO_REVIEW[18:] + ["code_reviewer", "review_mutant", "merge_origin",
			"mode_check", "verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-gate"), **{"gate.static-gate.calls": 3})),
	Scenario("review-must-fix-role", "reviewer must-fix goes to the flow judge, which routes qa, then the developer", reviewBody,
		topics=("rehearse-review",),
		script=dict(PLAIN, **{"code-reviewer": [changes(**{"FIX-DEVELOPER": "F2", "FIX-QA": "F1"}),
			changes(**{"FIX-DEVELOPER": "F3", "FIX-QA": "none"}), approve()],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: must-fix qa F1 add the case\nDECISION: must-fix developer F2 fix it"},
				{"STATUS": "DONE", "BODY": "DECISION: must-fix developer F3 rename it"}]}),
		expectedRoutes={"run": UPTO_REVIEW + ["code_reviewer", "judge_route", "count_to_qa", "qa_snapshot", "qa", "qa_guard",
			"red_cases", "red_check", "qa_start", QA_GROUP, "qa_join", "commit_qa", "restore_message"] + DEVELOPER_ROUND + ["code_reviewer", "judge_route",
			"count_to_developer"] + DEVELOPER_ROUND + ["code_reviewer", "review_mutant", "merge_origin", "mode_check",
			"verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=landed("rehearse-review")),
	Scenario("review-qa-only-skips-developer", "reviewer must-fix the judge routes to qa alone: qa runs, the developer does not",
		namedBody("rehearse-qaonly"), topics=("rehearse-qaonly",),
		script=dict(PLAIN, **{"code-reviewer": [changes(**{"FIX-DEVELOPER": "F2", "FIX-QA": "F1"}), approve()],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: must-fix qa F1 add the case"}]}),
		expectedRoutes={"run": UPTO_REVIEW + ["code_reviewer", "judge_route", "count_to_qa_only", "qa_snapshot", "qa", "qa_guard",
			"red_cases", "red_check", "qa_start", QA_GROUP, "qa_join", "commit_qa", "dev_start", DEV_GROUP, "dev_join", "crap_start", CRAP_GROUP, "gates_join",
			"code_reviewer", "review_mutant", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge",
			"finish_worktree", "todo_write"]},
		expectedEnd=landed("rehearse-qaonly")),
	Scenario("mutation-survivors-judged-qa-then-developer", "mutation survivors go to the flow judge, which routes qa, then the developer",
		namedBody("rehearse-survivors"), topics=("rehearse-survivors",),
		script=dict(PLAIN, **{"code-reviewer": [approve(), approve()],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: must-fix qa F1 add the boundary test\nDECISION: must-fix developer F2 "
				"remove the dead branch"}]}),
		gates={"mutation": [(BLOCK, "mutation-scan findings: one survivor"), (PASS, "")]},
		expectedRoutes={"run": UPTO_REVIEW + ["code_reviewer", "review_mutant", "judge_route", "count_to_qa", "qa_snapshot", "qa",
			"qa_guard", "qa_start", QA_GROUP, "qa_join", "commit_qa", "restore_message"] + DEVELOPER_ROUND + ["code_reviewer",
			"review_mutant", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-survivors"), **{"gate.mutation.calls": 2})),
	Scenario("crap-block-recorded", "a CRAP block is recorded: the round goes on to the commit and the reviewer, not the developer",
		namedBody("rehearse-crap"), topics=("rehearse-crap",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		gates={"crap-gate": [(BLOCK, "crap-gate findings: one function over the limit")]},
		expectedRoutes={"run": HAPPY},
		expectedEnd=dict(landed("rehearse-crap"), **{"gate.crap-gate.calls": 1})),
	Scenario("follow-up-todo", "approval with a follow-up: the flow judge writes plans/todo.md", followUpBody,
		topics=("rehearse-followup",),
		script=dict(PLAIN, **{"code-reviewer": [approve(**{"FOLLOW-UP": "F1"})],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: todo I1 record the cleanup for later"}]}),
		expectedRoutes={"run": UPTO_REVIEW + ["code_reviewer", "review_followups", "review_mutant", "merge_origin", "mode_check",
			"verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-followup"), **{"rehearse-followup.todo": [
			f"- [rehearse-followup] {REHEARSAL_DATE} record the cleanup for later"]})),
	Scenario("main-moved", "main moved before the merge: the gates and the reviewer run again", movedBody,
		topics=("rehearse-moved",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		hooks={"code-reviewer": mainMoves("def other():\n\treturn 1\n", "src/other.py")},
		expectedRoutes={"run": MOVED},
		expectedEnd=dict(landed("rehearse-moved"), **{"gate.static-gate.calls": 3})),
	Scenario("merge-conflict", "merge conflict: the developer resolves it, the gates and the reviewer run again", conflictBody,
		topics=("rehearse-conflict",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		hooks={"developer": conflictDeveloper, "code-reviewer": mainMoves("def add(a, b):\n\treturn a + b  # main\n",
			"src/calc.py")},
		expectedRoutes={"run": UPTO_REVIEW + ["code_reviewer", "review_mutant", "merge_origin", "conflict_route",
			"conflict_next", "developer_snapshot", "developer", "developer_guard", "conflict_next", "qa_start", QA_GROUP,
			"qa_join", "dev_start", DEV_GROUP, "dev_join", "crap_start", CRAP_GROUP, "gates_join", "merge_complete"]
			+ MERGE_STAGE + ["code_reviewer", "review_mutant", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge",
			"finish_worktree", "todo_write"]},
		expectedEnd=landed("rehearse-conflict")),
	Scenario("two-topics-move-front", "two topics ready together: the third moves to the front of the merge queue",
		twoTopicsBody, topics=("rehearse-head", "rehearse-second", "rehearse-third"),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		expectedRoutes={"rehearse-head": HAPPY, "rehearse-second": MOVED, "rehearse-third": MOVED},
		expectedEnd=dict(landed("rehearse-head"), **landed("rehearse-second"), **landed("rehearse-third"),
			**{"finish order": ["rehearse-head", "rehearse-third", "rehearse-second"]})),
	Scenario("stop-resume", "stop a held run, then resume it from its checkpoint", stopBody, topics=("rehearse-stop",),
		script=dict(PLAIN, **{"code-reviewer": [approve()]}),
		expectedRoutes={"first": ["create_worktree", "plan_setup", "qa_snapshot", "qa"],
			"resume": HAPPY[3:]},
		expectedEnd=dict(landed("rehearse-stop"), **{"stop said stopped": True, "held child exit": 0,
			"state after stop": "stopped", "node after stop": "qa"})),
	Scenario("stop-answer-finish", "a judge stop at the developer, the person's answer, then the run to its end", answerBody,
		topics=("rehearse-answer",),
		script={"qa": [DONE], "developer": [{"STATUS": "BLOCKED"}, DONE], "code-reviewer": [approve()],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: ask-user which fix does the person want?"}]},
		expectedRoutes={
			"stop": UPTO_REVIEW[:UPTO_REVIEW.index("developer") + 1] + ["judge", "needs_decision"],
			"answer": ["needs_decision"] + DEVELOPER_ROUND + ["code_reviewer", "review_mutant", "merge_origin", "mode_check",
				"verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-answer"), **{"answer finished": True, "answer in developer prompt": True})),
	Scenario("held-merge-command-finish", "a merge held for review: the person's merge command merges it and finishes", heldBody,
		topics=("rehearse-held",), script=dict(PLAIN, **{"code-reviewer": [approve()]}), hooks={"developer": heldSettings},
		expectedRoutes={
			"stop": HAPPY[:HAPPY.index("local_merge") + 1] + ["needs_decision"],
			"merge": ["needs_decision", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-held"), **{"merge finished": True, "judge calls": 0})),
	Scenario("held-merge-target-moved", "a held merge whose target moved: the approval merges the target in, reruns the gates and the reviewer, then merges", heldMovedBody,
		topics=("rehearse-held-moved",), script=dict(PLAIN, **{"code-reviewer": [approve(), approve()]}), hooks={"developer": heldSettings},
		expectedRoutes={
			"stop": HAPPY[:HAPPY.index("local_merge") + 1] + ["needs_decision"],
			"merge": ["needs_decision", "merge_origin", "merge_start", ("merge_coverage", "merge_security", "merge_static"),
				"merge_dev_join", "merge_crap_start", ("merge_crap", "merge_mutation"), "merge_gates_join", "code_reviewer",
				"review_mutant", "merge_origin", "mode_check", "verify_merge", "facts", "local_merge", "finish_worktree", "todo_write"]},
		expectedEnd=dict(landed("rehearse-held-moved"), **{"merge finished": True, "judge calls": 0})),
	Scenario("feature-flow-spec-revision", "feature-flow revises the plan after a spec review, then completes", featureBody,
		topics=("rehearse-feature-revision",), branchType="feature", script=dict(PLAIN, **{"code-reviewer": [approve()],
			"qa-planner": [{"STATUS": "DONE", "QUESTIONS": "none", "BODY": ""}],
			"spec-reviewer": [{"STATUS": "DONE", "VERDICT": "CHANGES REQUESTED", "QUESTIONS": "none", "BODY": "clarify acceptance criteria"},
				{"STATUS": "DONE", "VERDICT": "APPROVE", "QUESTIONS": "none", "BODY": ""}],
			"verifier": [{"STATUS": "DONE", "VERDICT": "pass", "BODY": "V1 ok: the flow runs - the scripted verifier"}]}),
		expectedRoutes={"run": ["create_worktree", "plan_setup", "plan", "route_plan_questions", "spec_review", "route_spec_verdict",
			"count_spec_revise", "plan_revise", "route_revise_questions", "spec_review", "route_spec_verdict", "route_spec_questions",
			"qa_tests", "red_cases", "red_check", "qa_tests_security", "qa_tests_static", "commit_tests", "developer", "route_needs_test", ("security_dev", "static_dev"),
			"coverage_dev", "crap_dev", "mutation_dev", "commit_impl", "count_review", "code_review", "route_review_verdict",
			"review_followups", "review_mutant", "route_auto_survivors", "verify", "verifier", "route_verdict", "merge", "mode_check",
			"facts", "local_merge", "finish_worktree", "todo_write"]}, expectedEnd=landed("rehearse-feature-revision")),
	Scenario("feature-flow-verifier-fail", "feature-flow routes a failed verifier result to a decision", featureVerifierFailBody,
		topics=("rehearse-feature-verifier-fail",), branchType="feature", script=dict(PLAIN, **{"code-reviewer": [approve()],
			"qa-planner": [{"STATUS": "DONE", "QUESTIONS": "none", "BODY": ""}],
			"spec-reviewer": [{"STATUS": "DONE", "VERDICT": "APPROVE", "QUESTIONS": "none", "BODY": ""}],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: none"}],
			"verifier": [{"STATUS": "DONE", "VERDICT": "fail", "BODY": "V1 fail: flow runs - scripted verifier failure"}]}),
		gates={"verify": [(PASS, "")]},
		expectedRoutes={"run": ["create_worktree", "plan_setup", "plan", "route_plan_questions", "spec_review", "route_spec_verdict",
			"route_spec_questions", "qa_tests", "red_cases", "red_check", "qa_tests_security", "qa_tests_static", "commit_tests", "developer", "route_needs_test",
			("security_dev", "static_dev"), "coverage_dev", "crap_dev", "mutation_dev", "commit_impl", "count_review", "code_review",
			"route_review_verdict", "review_followups", "review_mutant", "route_auto_survivors", "verify", "verifier", "route_verdict",
			"judge_verify", "queue_verify_route", "needs_decision"]},
		expectedEnd={"rehearse-feature-verifier-fail.worktree_removed": False, "rehearse-feature-verifier-fail.branch_kept": True,
			"rehearse-feature-verifier-fail.merged": False, "rehearse-feature-verifier-fail.plan_removed": False,
			"rehearse-feature-verifier-fail.run_deleted": False, "gate.verify.calls": 1}),
	Scenario("feature-flow-qa-gate-block", "feature-flow retries QA after a blocked scanner before committing tests", featureBody,
		topics=("rehearse-feature-qa-block",), branchType="feature", script=dict(PLAIN, **{"code-reviewer": [approve()],
			"qa-planner": [{"STATUS": "DONE", "QUESTIONS": "none", "BODY": ""}],
			"spec-reviewer": [{"STATUS": "DONE", "VERDICT": "APPROVE", "QUESTIONS": "none", "BODY": ""}],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: none"}],
			"verifier": [{"STATUS": "DONE", "VERDICT": "pass", "BODY": "V1 ok: scripted verifier"}]}),
		gates={"security-gate": [(BLOCK, "QA test finding"), (PASS, "")]},
		expectedRoutes={"run": ["create_worktree", "plan_setup", "plan", "route_plan_questions", "spec_review", "route_spec_verdict",
			"route_spec_questions", "qa_tests", "red_cases", "red_check", "qa_tests_security", "qa_tests", "red_cases", "red_check",
			"qa_tests_security", "qa_tests_static", "commit_tests", "developer", "route_needs_test", ("security_dev", "static_dev"),
			"coverage_dev", "crap_dev", "mutation_dev", "commit_impl", "count_review", "code_review", "route_review_verdict",
			"review_followups", "review_mutant", "route_auto_survivors", "verify", "verifier", "route_verdict", "merge", "mode_check",
			"facts", "local_merge", "finish_worktree", "todo_write"]}, expectedEnd=landed("rehearse-feature-qa-block")),
	Scenario("feature-flow-qa-gate-error", "feature-flow stops on a QA scanner error before committing or handing off", featureBody,
		topics=("rehearse-feature-qa-error",), branchType="feature", script=dict(PLAIN, **{
			"qa-planner": [{"STATUS": "DONE", "QUESTIONS": "none", "BODY": ""}],
			"spec-reviewer": [{"STATUS": "DONE", "VERDICT": "APPROVE", "QUESTIONS": "none", "BODY": ""}]}),
		gates={"security-gate": [("error", "scanner unavailable")]},
		expectedRoutes={"run": ["create_worktree", "plan_setup", "plan", "route_plan_questions", "spec_review", "route_spec_verdict",
			"route_spec_questions", "qa_tests", "red_cases", "red_check", "qa_tests_security", "needs_decision"]},
		expectedEnd={"rehearse-feature-qa-error.worktree_removed": False, "rehearse-feature-qa-error.branch_kept": True,
			"rehearse-feature-qa-error.merged": True, "rehearse-feature-qa-error.plan_removed": False,
			"rehearse-feature-qa-error.run_deleted": False, "gate.security-gate.calls": 1}),
	Scenario("feature-flow-happy-path", "feature/ branch: the feature-flow blueprint to finish and cleanup", featureBody,
		topics=("rehearse-feature",), branchType="feature", script=dict(PLAIN, **{"code-reviewer": [approve()],
			"qa-planner": [{"STATUS": "DONE", "QUESTIONS": "none", "BODY": ""}],
			"spec-reviewer": [{"STATUS": "DONE", "VERDICT": "APPROVE", "QUESTIONS": "none", "BODY": ""}],
			"flow-judge": [{"STATUS": "DONE", "BODY": "DECISION: none"}],
			"verifier": [{"STATUS": "DONE", "VERDICT": "pass", "BODY": "V1 ok: the flow runs - the scripted verifier"}]}),
		expectedRoutes={"run": ["create_worktree", "plan_setup", "plan", "route_plan_questions", "spec_review",
			"route_spec_verdict", "route_spec_questions", "qa_tests", "red_cases", "red_check", "qa_tests_security", "qa_tests_static", "commit_tests", "developer",
				"route_needs_test", ("security_dev", "static_dev"), "coverage_dev", "crap_dev", "mutation_dev", "commit_impl",
				"count_review", "code_review", "route_review_verdict", "review_followups", "review_mutant", "route_auto_survivors",
				"verify", "verifier", "route_verdict", "merge", "mode_check", "facts", "local_merge", "finish_worktree",
				"todo_write"]}, expectedEnd=landed("rehearse-feature")),
]


def main(argv=None):
	argv = list(sys.argv[1:] if argv is None else argv)
	if argv[:1] == ["--child"]:
		return childMain(argv[1:])
	parser = argparse.ArgumentParser(prog="python3 -m driver.rehearsal",
		description="Rehearse the minor-fix graph: the real life with scripted model and gates, per scenario.")
	parser.add_argument("--scenario", action="append", metavar="NAME", help="run only this scenario (repeatable)")
	parser.add_argument("--keep", action="store_true", help="keep each scenario's temporary root and print its path")
	parser.add_argument("--list", action="store_true", help="list the scenarios and exit")
	args = parser.parse_args(argv)
	if args.list:
		for scenario in SCENARIOS:
			print(f"{scenario.name}: {scenario.title}")
		return exitCode("match")
	names = {scenario.name for scenario in SCENARIOS}
	unknown = [name for name in args.scenario or [] if name not in names]
	if unknown:
		parser.error(f"unknown scenario: {', '.join(unknown)}")
	try:
		return runRehearsal([scenarioNamed(name) for name in args.scenario] if args.scenario else None, keep=args.keep)
	except (OSError, config.ConfigError, subprocess.SubprocessError) as error:
		print(f"error: {error}", file=sys.stderr)
		return exitCode("error")


if __name__ == "__main__":
	sys.exit(main())
