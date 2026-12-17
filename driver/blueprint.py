"""Blueprints: a flow written as a JSON file, checked, and compiled to a LangGraph graph whose nodes are the driver's own factories.

A blueprint is {"schema": "driver-blueprint/1", "start": <node id>, "inputs": [<state key>...], "nodes": [...], "edges": [...]};
blueprint_schema.json holds its shape. The blueprint carries data only. Each node emits outcomes, and an edge
{"from", "on", "to"} takes one outcome ("*" takes every outcome of its node that has no edge of its own):
- role: a role of driver_agent_roles. The node is the role's factory (nodes.roleNode, qa_node.qaNode, ...) with the
  per-role budget, the evidence directory and the prompt the factory has. Outcome done (STATUS DONE), blocked (STATUS
  BLOCKED) or other (any other STATUS, a missing one included; a factory's own error verdict is other too). With "limit"
  (budget section.key), a CHECKPOINT is outcome checkpoint (the same role runs again) until the run of CHECKPOINTs passes
  the limit, then exhausted; a role without "limit" takes a CHECKPOINT as other. A flow-judge node carries "decision"
  (driver_flow_judge_kinds): its material is the state message (or the gate's message) and the report text of the last role
  run (last_report), else the no-reason text; its DECISION lines are read from its body; a judge node is the only role node
  with "decision". A qa or developer role carries "guard" (its own permission): the compiler wraps its factory with the role
  guard (role_guard.py), and an alert or error is blocked. Read-only roles (driver_read_only_roles) carry no guard: the
  kernel limit keeps them from writing the worktree.
- gate: a gate of driver_gate_kinds. The node is the gate's factory with its scanner default. Outcomes pass (pass or
  skipped), block, error. With "limit", blocks in a row past the limit give exhausted instead of block.
- commit: "commit_kind" tests or impl. The node is the commit node (commit_node.makeCommitNode). Outcomes committed,
  refused (nothing to commit, or refused), error; with "limit", refusals in a row past the limit give exhausted.
- red-cases: the red-cases node (red_cases.redCasesNode): outcome cases (qa's added tests are the red-check cases) or empty.
- route: reads the header field of the role node "from" and takes the first case whose key is the value or the start of
  it followed by a space ("" matches an empty or missing field). Outcomes: the case values and "default".
- count: counts its own visits against "limit" (home.json section.key). Outcomes under, over. With "after_approve"
  (a limit) and "approved_by" (a role node), once that role has reported APPROVE its visits are counted apart against
  "after_approve"; the visits before it keep "limit".
- queue: the fixes a flow-judge decision queued; a pop dispatches the next one.
- interrupt: interrupt() of the kind named in "interrupt" (driver_interrupt_kinds). A stop: when the person answers, the run
  returns to the node it stopped at (returnNodeOf), a role there gets the answer in its prompt, the run's counts are reset (every
  stop that comes again asks again), and a local merge stop's held review is lifted on the approval (REVIEW_APPROVAL).
- merge: the merge of the target branch into the worktree (merge_origin_node): outcomes merged (HEAD moved), up_to_date,
  conflict, error. The merge stage is the blueprint's own nodes, as minor_fix builds it: after a merge that moved HEAD the
  merge-stage gates (a node with "merge_stage": true; a gate with it runs on the committed merge, not the uncommitted change),
  the code reviewer and the review-mutant gate run again, bounded by a count node. Then the flow mode (flow_mode step) picks
  the local merge (local_merge step, queued like minor_fix's) or the person's PR merge (pr_wait step, an interrupt), then
  finish_worktree (which records the run's cost) and todo_write (the recorded todos, then the plan's delete) end the flow.
- step: a driver step of a worktree's life, named by "step" (STEPS): create_worktree, plan_setup, flow_mode, facts,
  local_merge, pr_wait, finish_worktree, todo_write, and review_followups (the reviewer's follow-up items, judged by
  followUpNode). Its outcomes are read from its factory's update (stepOutcomeOf). "end" as an edge target is the flow's end.

Every role run is numbered by the state key role_runs, which the factories see as their round (failed_rounds): their evidence
and commit identity are then never shared between two runs of one node.

check() refuses everything it can find and lists each reason: schema violations, unknown kinds, roles, gates, steps, interrupt
kinds or limits, missing keys, keys of another kind, dangling or duplicate edges, an outcome without an edge, a node that
cannot be reached from start, a loop that no bounding edge breaks (a count node's out-edges, a limited gate's block or a
limited commit's refused), a merge reachable without a driver_blueprint_merge_requires node, the end reached without a
driver_blueprint_end_requires node, and a node that needs a state key (an input, or a key a node before it on every path
produces) that is neither in the inputs nor produced before it.
"""

import json
import operator
import os
import pathlib
import re
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, START, StateGraph

from driver import (change_source, config, coverage_gate, create_worktree_node, crap_gate, finish_worktree_node, git,
	local_merge_node, merge_checks, merge_origin_node, merge_queue, role_guard, run_cost, security_gate, static_gate, todo_node,
	worktree_life)
from driver.adapter import BODY_KEY, productionRunner
from driver.agent_report import textOf
from driver.budgets import roleBudgets
from driver.code_reviewer_node import codeReviewerNode
from driver.flow_judge_node import ASK_USER, CLEAR, MUST_FIX, decisionsOf, flowJudgeNode, followUpNode
from driver.investigator_node import investigatorNode
from driver.minor_fix import (LOCAL_MODE, PR_MODE, REVIEW_APPROVAL, committedNode, developerPromptOf, flowModeReader,
	mergeItemsByKey, mutationScannerOf, redScannerOf, reviewMutantScannerOf, staticBranchNode, todayText)
from driver.nodes import (coverageGateNode, crapGateNode, interruptNode, mutationGateNode, planGuard, redCheckNode,
	reviewMutantGateNode, roleNode, scriptCommitNode, securityGateNode)
from driver.qa_node import qaNode
from driver.qa_planner_node import qaPlannerNode
from driver.red_cases import redCasesNode
from driver.spec_reviewer_node import specReviewerNode
from driver.verifier_node import verifierNode
from driver import mutation_gate, topic_tmp, verify_gate

BLUEPRINT_DIR = pathlib.Path(__file__).with_name("blueprints")
FEATURE_FLOW_PATH = BLUEPRINT_DIR / "feature-flow.json"
SCHEMA_PATH = pathlib.Path(__file__).with_name("blueprint_schema.json")
SCHEMA_VERSION = "driver-blueprint/1"
ANY = "*"
END_TARGET = "end"  # an edge's target that ends the flow (LangGraph's END)
RETURN_TARGET = "return"  # an edge's target for a deferred queue: the node that was blocked (stuck_return), chosen at run time
RETURN_PREFIX = "return:"  # the conditional edge's key for a return to a node
COMMIT_KINDS = ("tests", "impl")
TERMINAL = ("interrupt",)  # a stop: its way back is the run's stuck node (returnNodeOf), not an edge
MERGE_OUTCOMES = ("merged", "up_to_date", "conflict", "error")
MERGE_STAGE_KINDS = ("role", "gate", "step", "merge")  # the kinds a merge_stage flag may name (queued, and committed for a gate)
KIND_KEYS = {
	"role": {"id", "kind", "role", "limit", "decision", "guard", "merge_stage"},
	"gate": {"id", "kind", "gate", "limit", "merge_stage"},
	"commit": {"id", "kind", "commit_kind", "limit"},
	"red-cases": {"id", "kind"},
	"route": {"id", "kind", "from", "field", "state", "cases", "default"},
	"count": {"id", "kind", "limit", "after_approve", "approved_by"},
	"interrupt": {"id", "kind", "interrupt"},
	"merge": {"id", "kind"},
	"step": {"id", "kind", "step", "merge_stage"},
	"queue": {"id", "kind", "from", "nothing", "answer", "done", "deferred"},
}
KIND_REQUIRED = {
	"role": ("role",),
	"gate": ("gate",),
	"commit": ("commit_kind",),
	"red-cases": (),
	"route": ("from", "field", "cases", "default"),
	"count": ("limit",),
	"interrupt": ("interrupt",),
	"merge": (),
	"step": ("step",),
	"queue": (),
}
# The driver's steps of a worktree's life (the minor-fix graph's own nodes): name -> (outcomes, the state keys it reads, the
# state keys it writes). The factories are built in Builder.lifeFn; the outcome is stepOutcomeOf.
STEPS = {
	"create_worktree": (("created", "refused", "error"), ("main_dir", "topic"), ("create_status", "cwd", "topic")),
	"plan_setup": (("ok", "error"), ("main_dir", "topic", "cwd"), ("plan_status", "plan", "protected_plan", "plan_fingerprint",
		"verify_planned", "verifier_planned")),
	"flow_mode": (("local", "pr", "none"), ("cwd",), ("flow_mode",)),
	"facts": (("ok", "error"), ("cwd",), ("facts_error",)),
	"local_merge": (("merged", "held", "refused", "error"), ("cwd",), ("merge_status",)),
	"pr_wait": (("merged", "refused"), (), ("merge_status",)),
	"finish_worktree": (("removed", "not_ready", "skipped", "error"), ("cwd", "main_dir", "topic"), ("finish_status", "cost_status")),
	"todo_write": (("written", "error"), ("main_dir", "topic"), ("todo_status",)),
	"review_followups": (("clear", "must_fix", "ask_user", "error"), ("cwd", "plan"), ("followup_outcome", "followup_items")),
	"merge": (MERGE_OUTCOMES, ("cwd",), ("merge_status",)),
}
# the state key each step's outcome is read from (the others are read by stepOutcomeOf)
STEP_VALUE_KEYS = {"create_worktree": "create_status", "plan_setup": "plan_status", "flow_mode": "flow_mode",
	"local_merge": "merge_status", "pr_wait": "merge_status", "finish_worktree": "finish_status", "todo_write": "todo_status",
	"merge": "merge_status"}
# a stop returns to its stuck node, except the local merge: the approval queues again and merges the target first
RETURN_NODES = {"local_merge": "merge"}
ENTER_QUEUE_STEPS = ("local_merge", "pr_wait")  # steps that wait their turn in the merge queue (local mode) when they are merge stage
LEAVE_QUEUE_STEPS = ("finish_worktree",)  # a run leaves the queue before its finish (minor_fix leavingQueue)
FIX_ROLES = ("qa", "developer")  # the roles a must-fix line may name (flow_decisions.py mustFixQueue)
JUDGE_ROLE = "flow-judge"
# The roles whose changes the role guard checks (role_guard.py, as minor_fix wires them): the blueprint's "guard" names the
# role's own permission, and must be that name. Read-only roles (driver_read_only_roles) need no guard: the kernel limit
# (Landlock, RoleRunner) keeps them from writing the worktree at all.
GUARD_ROLES = ("qa", "developer")
# The state key of the report text of the last role run: a flow-judge's material (the report it judges) is read from it.
LAST_REPORT = "last_report"
LAST_NODE = "last_node"  # the node that ran last (minor_fix's last_node: the stop reads it, merge_checks' approval reads it)

# What a node needs in the state, and what it produces (check() and the data reasons). Roles and commits need the run and
# the worktree; the rest is the state the factories read.
ROLE_NEEDS = {
	"qa-planner": ("plan",),
	"spec-reviewer": ("plan", "test_plan"),
	"qa": ("test_plan",),
	JUDGE_ROLE: ("plan", LAST_REPORT),  # the judge decides the report of the role before it (materialOf)
	"verifier": ("plan", "branch", "inferred_spec"),
}
GATE_NEEDS = {
	"static-gate": ("cwd",),
	"coverage-gate": ("cwd",),
	"red-check": ("cwd", "red_check_files", "red_check_cases"),
	"crap-gate": ("cwd", "static_facts", "coverage_report"),
	"mutation": ("cwd", "static_facts", "coverage_report", "coverage_seconds", "coverage_workers"),
	"security-gate": ("cwd",),
	"verify": ("cwd", "topic", "run", "verify_planned"),
}
GATE_PRODUCES = {
	"static-gate": ("static_facts",),
	"coverage-gate": ("coverage_report", "coverage_seconds", "coverage_workers"),
	"verify": ("verify_outcome",),
	"mutation": ("mutation_survivors", "mutation_results"),  # every mutation run writes both (a pass has no survivors)
	"crap-gate": ("crap_report",),
}
ROLE_PRODUCES = {"code-reviewer": ("inferred_spec",)}  # the approval of the code reviewer writes the inferred spec
KIND_PRODUCES = {"red-cases": ("red_check_files", "red_check_cases")}

# The verdict key of a role factory (its update's outcome): error is the factory's own failed check.
VERDICT_KEYS = {
	"qa": "qa_outcome",
	"qa-planner": "qa_planner_outcome",
	"spec-reviewer": "spec_review_outcome",
	JUDGE_ROLE: "flow_judge_outcome",
	"code-reviewer": "review_outcome",
	"verifier": "verifier_outcome",
}
ERROR_VERDICT = "error"
STATUS_BLOCKED = "BLOCKED"
STATUS_CHECKPOINT = "CHECKPOINT"
STATUS_DONE = "DONE"
ERROR_STATUS = "ERROR"  # the status a failed factory check reads as: any other STATUS, so other
COMMIT_NOTHING = "nothing"  # commit_status of a commit with nothing to commit: a refusal of the round, not an error


class BlueprintError(Exception):
	"""A blueprint that is refused: every reason found, one per line."""

	def __init__(self, reasons):
		self.reasons = list(reasons)
		super().__init__("\n".join(self.reasons))


# --- shape: a small JSON Schema reader for the keywords blueprint_schema.json uses ---

def resolveRef(root, ref):
	node = root
	for part in ref.removeprefix("#/").split("/"):
		node = node[part]
	return node


def typeMatches(value, typeName):
	if typeName == "object":
		return isinstance(value, dict)
	if typeName == "array":
		return isinstance(value, list)
	if typeName == "string":
		return isinstance(value, str)
	if typeName == "integer":
		return isinstance(value, int) and not isinstance(value, bool)
	if typeName == "boolean":
		return isinstance(value, bool)
	return True


def schemaErrors(value, schema, root, path="$"):
	if "$ref" in schema:
		return schemaErrors(value, resolveRef(root, schema["$ref"]), root, path)
	if "const" in schema and value != schema["const"]:
		return [f"{path}: must be {schema['const']!r}"]
	typeName = schema.get("type")
	if typeName and not typeMatches(value, typeName):
		return [f"{path}: must be {typeName}"]
	errors = []
	if isinstance(value, str):
		if len(value) < schema.get("minLength", 0):
			errors.append(f"{path}: shorter than {schema['minLength']} characters")
		if "pattern" in schema and not re.search(schema["pattern"], value):
			errors.append(f"{path}: {value!r} does not match {schema['pattern']}")
	if isinstance(value, list):
		if len(value) < schema.get("minItems", 0):
			errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
		for index, item in enumerate(value):
			errors += schemaErrors(item, schema.get("items", {}), root, f"{path}[{index}]")
	if isinstance(value, dict):
		for key in schema.get("required", []):
			if key not in value:
				errors.append(f"{path}: missing {key}")
		properties = schema.get("properties", {})
		extra = schema.get("additionalProperties", True)
		for key, item in value.items():
			if key in properties:
				errors += schemaErrors(item, properties[key], root, f"{path}.{key}")
			elif extra is False:
				errors.append(f"{path}: unknown key {key}")
			elif isinstance(extra, dict):
				errors += schemaErrors(item, extra, root, f"{path}.{key}")
	return errors


# --- meaning: what check() refuses beyond the shape ---

def outcomesOf(node):
	kind = node.get("kind")
	limited = "limit" in node
	if kind == "role":
		return ("done", "other", "blocked") + (("checkpoint", "exhausted") if limited else ())
	if kind == "gate":
		return ("pass", "block", "error") + (("exhausted",) if limited else ())
	if kind == "commit":
		return ("committed", "refused", "error") + (("exhausted",) if limited else ())
	if kind == "red-cases":
		return ("cases", "empty")
	if kind == "merge":
		return MERGE_OUTCOMES
	if kind == "step":
		return STEPS[node["step"]][0]
	if kind == "count":
		return ("under", "over")
	if kind == "queue":
		if "from" in node:  # an entry: the judge's decision lines
			return ("qa", "developer", "stop", node.get("nothing", "stop")) + ((node["answer"],) if "answer" in node else ()) \
				+ (("deferred",) if node.get("deferred") else ())
		return ("qa", "developer", node.get("done", "stop"))  # a pop: the next queued fix, or done
	if kind == "route":
		cases = node.get("cases") or {}
		return tuple(dict.fromkeys([*cases.values(), node.get("default", "")]))
	return ()


def limitValue(path):
	"""The value of a limit (home.json section.key), or raises config.ConfigError when it is missing or not a count."""
	section, _, key = path.partition(".")
	value = config.homeValue(section, key)
	if isinstance(value, bool) or not isinstance(value, int) or value < 1:
		raise config.ConfigError(f"home.json {section}.{key} must be a whole number of at least 1")
	return value


def indexNodes(bp):
	nodes, reasons = {}, []
	for node in bp["nodes"]:
		if node["id"] in nodes:
			reasons.append(f"duplicate node id {node['id']}")
		if node["id"] == END_TARGET:
			reasons.append(f"node id {END_TARGET} is the flow's end, not a node")
		nodes.setdefault(node["id"], node)
	if bp["start"] not in nodes:
		reasons.append(f"start {bp['start']} is not a node")
	return nodes, reasons


def nodeReasons(node, nodes):
	nodeId, kind = node["id"], node["kind"]
	if kind not in KIND_KEYS:
		return [f"unknown node kind {kind!r} at node {nodeId}"]
	where = f"node {nodeId} ({kind})"
	required = routeKeysOf(node) if kind == "route" else KIND_REQUIRED[kind]
	reasons = [f"{where}: missing {key}" for key in required if key not in node]
	reasons += [f"{where}: key {key} does not belong to a {kind} node"
		for key in sorted(set(node) - KIND_KEYS[kind])]
	if kind == "route" and "state" in node and ({"from", "field"} & set(node)):
		reasons.append(f"{where}: a state route reads a state key, not a role header (no from or field)")
	if kind == "role" and node.get("role") not in config.driverValue("driver_agent_roles"):
		reasons.append(f"{where}: unknown role {node.get('role')!r}")
	if kind == "role":
		reasons += decisionReasons(where, node) + guardReasons(where, node)
	if kind == "gate" and node.get("gate") not in config.driverValue("driver_gate_kinds"):
		reasons.append(f"{where}: unknown gate {node.get('gate')!r}")
	if kind == "commit" and node.get("commit_kind") not in COMMIT_KINDS:
		reasons.append(f"{where}: commit_kind must be one of {', '.join(COMMIT_KINDS)}")
	if kind == "interrupt" and node.get("interrupt") not in config.driverValue("driver_interrupt_kinds"):
		reasons.append(f"{where}: unknown interrupt kind {node.get('interrupt')!r}")
	if kind == "route" and "from" in node and nodes.get(node["from"], {}).get("kind") != "role":
		reasons.append(f"{where}: from {node['from']} must be a role node (the route reads its header)")
	if kind == "step" and node.get("step") not in STEPS:
		reasons.append(f"{where}: unknown step {node.get('step')!r} (one of {', '.join(STEPS)})")
	if "merge_stage" in node and kind not in MERGE_STAGE_KINDS:
		reasons.append(f"{where}: merge_stage belongs to a role, gate, step or merge node only")
	if "deferred" in node and not (kind == "queue" and "from" in node):
		reasons.append(f"{where}: deferred belongs to an entry queue node (one with from) only")
	if "limit" in node and kind in ("role", "gate", "commit", "count"):
		reasons += limitReasons(where, node["limit"])
	if kind == "count" and "after_approve" in node:
		reasons += limitReasons(where, node["after_approve"])
	if kind == "count" and ("after_approve" in node) != ("approved_by" in node):
		reasons.append(f"{where}: after_approve and approved_by go together")
	if kind == "count" and "approved_by" in node and nodes.get(node["approved_by"], {}).get("kind") != "role":
		reasons.append(f"{where}: approved_by {node['approved_by']} must be a role node")
	if kind == "queue":
		reasons += queueReasons(where, node, nodes)
	return reasons


def routeKeysOf(node):
	"""The keys a route node needs: a state route reads a state key (state), a header route reads a role's header (from, field)."""
	return ("state", "cases", "default") if "state" in node else ("from", "field", "cases", "default")


def decisionReasons(where, node):
	"""A flow-judge node names its decision kind (a driver_flow_judge_kinds name); no other role has one."""
	kinds = config.driverValue("driver_flow_judge_kinds")
	if node.get("role") == JUDGE_ROLE:
		if "decision" not in node:
			return [f"{where}: missing decision (the flow-judge decision kind)"]
		if node["decision"] not in kinds:
			return [f"{where}: decision {node['decision']!r} is not one of {', '.join(kinds)}"]
		return []
	if "decision" in node:
		return [f"{where}: decision belongs to a flow-judge node only"]
	return []


def guardReasons(where, node):
	"""A qa or developer role names its guard, which is that role's own permission (GUARD_ROLES); the other roles have none."""
	role = node.get("role")
	if role in GUARD_ROLES:
		if "guard" not in node:
			return [f"{where}: missing guard (the role guard of {role}: its own permission, {role})"]
		if node["guard"] != role:
			return [f"{where}: guard {node['guard']!r} must be {role!r} for the role {role}"]
		return []
	if "guard" in node:
		return [f"{where}: guard belongs to qa and developer nodes only (a read-only role is limited by the kernel)"]
	return []


def queueReasons(where, node, nodes):
	"""An entry (from: a flow-judge role) needs nothing; a pop (no from) needs done."""
	if "from" not in node:
		return [] if "done" in node else [f"{where}: missing done (a queue without from pops the queued fixes)"]
	reasons = [] if "nothing" in node else [f"{where}: missing nothing (the outcome when no fix is queued)"]
	if nodes.get(node["from"], {}).get("kind") not in ("role", "step"):
		reasons.append(f"{where}: from {node['from']} must be a role or step node (the decision lines it wrote)")
	return reasons


def limitReasons(where, path):
	try:
		limitValue(path)
	except config.ConfigError as error:
		return [f"{where}: unknown limit {path!r} ({error})"]
	return []


def edgeReasons(bp, nodes):
	reasons, seen = [], set()
	for edge in bp["edges"]:
		source, on, target = edge["from"], edge["on"], edge["to"]
		label = f"edge {source} --{on}--> {target}"
		if source not in nodes:
			reasons.append(f"{label}: dangling source {source}")
		if target not in nodes and target not in (END_TARGET, RETURN_TARGET):
			reasons.append(f"{label}: dangling target {target}")
		if target == RETURN_TARGET and not (on == "deferred" and nodes.get(source, {}).get("deferred")):
			reasons.append(f"{label}: return is the target of a deferred queue's deferred edge only")
		if (source, on) in seen:
			reasons.append(f"{label}: duplicate edge from {source} on {on}")
		seen.add((source, on))
		node = nodes.get(source)
		if node is None or node["kind"] not in KIND_KEYS:
			continue
		if node["kind"] in TERMINAL:
			reasons.append(f"{label}: {node['kind']} node {source} has no outgoing edges")
		elif on != ANY and on not in outcomesOf(node):
			reasons.append(f"{label}: {on} is not an outcome of {source} ({node['kind']})")
	return reasons


def routesOf(bp, nodes):
	"""{node id: {outcome: target id}}: an explicit edge takes its outcome, a "*" edge the rest."""
	explicit = {(edge["from"], edge["on"]): edge["to"] for edge in bp["edges"]}
	anyTarget = {edge["from"]: edge["to"] for edge in bp["edges"] if edge["on"] == ANY}
	routes = {}
	for nodeId, node in nodes.items():
		routes[nodeId] = {}
		if node["kind"] not in KIND_KEYS or node["kind"] in TERMINAL:
			continue
		for outcome in outcomesOf(node):
			target = explicit.get((nodeId, outcome), anyTarget.get(nodeId))
			if target is not None:
				routes[nodeId][outcome] = target
	return routes


def coverageReasons(nodes, routes):
	return [f"node {nodeId}: outcome {outcome} has no edge (add one, or an edge on {ANY})"
		for nodeId, node in nodes.items() if node["kind"] in KIND_KEYS and node["kind"] not in TERMINAL
		for outcome in outcomesOf(node) if outcome not in routes[nodeId]]


def reachableFrom(start, routes, avoid=frozenset()):
	if start in avoid:
		return set()
	seen, stack = {start}, [start]
	while stack:
		for target in routes.get(stack.pop(), {}).values():
			if target not in seen and target not in avoid and target != RETURN_TARGET:
				seen.add(target)
				stack.append(target)
	return seen


def boundingOutcome(node, outcome):
	"""True when taking this outcome counts a bound: a count node's edge, a limited gate's block or commit's refused, or a
	limited role's checkpoint (each run of CHECKPOINTs is capped by its limit)."""
	if node["kind"] in ("count", "queue"):  # a queue's pops consume a list fixed at its entry
		return True
	return "limit" in node and (node["kind"], outcome) in (("gate", "block"), ("commit", "refused"), ("role", "checkpoint"))


def cycleNode(graph):
	done, active = set(), set()

	def visit(nodeId):
		if nodeId in active:
			return nodeId
		if nodeId in done:
			return None
		active.add(nodeId)
		for target in graph.get(nodeId, ()):
			found = visit(target)
			if found is not None:
				return found
		active.discard(nodeId)
		done.add(nodeId)
		return None

	for nodeId in graph:
		found = visit(nodeId)
		if found is not None:
			return found
	return None


def loopReasons(nodes, routes):
	unbounded = {
		nodeId: [target for outcome, target in outcomes.items() if not boundingOutcome(nodes[nodeId], outcome)]
		for nodeId, outcomes in routes.items() if nodeId in nodes
	}
	found = cycleNode(unbounded)
	if found is None:
		return []
	# nosemgrep: string-concat-in-list — adjacent literals intentionally form one diagnostic string.
	return [f"unbounded loop through node {found}: every cycle needs a count node, or a limited gate's block or "
		"commit's refused, on its way round"]


def matchesRequirement(spec, node):
	kind, _, name = spec.partition(":")
	if kind == "gate":
		return node["kind"] == "gate" and node.get("gate") == name
	if kind == "step":
		return node["kind"] == "step" and node.get("step") == name
	return kind == "role" and node["kind"] == "role" and node.get("role") == name


def requirementReasons(nodes, routes, start):
	reasons = []
	merges = [nodeId for nodeId, node in nodes.items() if node["kind"] == "merge"]
	if not merges:
		reasons.append("no merge node")
	for spec in config.driverValue("driver_blueprint_merge_requires"):
		if spec.partition(":")[0] not in ("gate", "role") or not spec.partition(":")[2]:
			reasons.append(f"driver_blueprint_merge_requires entry {spec!r} is not gate:<name> or role:<name>")
			continue
		avoid = {nodeId for nodeId, node in nodes.items() if matchesRequirement(spec, node)}
		reached = reachableFrom(start, routes, avoid)
		reasons += [f"merge node {merge} is reachable without {spec}" for merge in merges if merge in reached]
	return reasons


def endReasons(nodes, routes, start):
	"""Every path from start to the flow's end passes each node named by driver_blueprint_end_requires (step, gate or role)."""
	reasons = []
	for spec in config.driverValue("driver_blueprint_end_requires"):
		if spec.partition(":")[0] not in ("gate", "role", "step") or not spec.partition(":")[2]:
			reasons.append(f"driver_blueprint_end_requires entry {spec!r} is not step:<name>, gate:<name> or role:<name>")
			continue
		avoid = {nodeId for nodeId, node in nodes.items() if matchesRequirement(spec, node)}
		if END_TARGET in reachableFrom(start, routes, avoid):
			reasons.append(f"the end of the flow is reachable without {spec}")
	return reasons


def needsOf(node):
	"""The state keys a node reads: its factory's inputs (the state keys the factory reads)."""
	kind = node["kind"]
	if kind == "role":
		return ("cwd", "run") + ROLE_NEEDS.get(node.get("role"), ())
	if kind == "gate":
		return GATE_NEEDS.get(node.get("gate"), ("cwd",))
	if kind == "commit":
		return ("cwd", "run")
	if kind == "red-cases":
		return ("cwd",)
	if kind == "route" and "state" in node:
		return (node["state"],)
	if kind == "step":
		return STEPS[node["step"]][1]
	if kind == "merge":
		return STEPS["merge"][1]
	return ()


def producesOf(node):
	"""The state keys a node writes on a pass or a result (the keys the factory's update sets)."""
	if node["kind"] == "gate":
		return GATE_PRODUCES.get(node.get("gate"), ())
	if node["kind"] == "step":
		return STEPS[node["step"]][2]
	if node["kind"] == "merge":
		return STEPS["merge"][2]
	if node["kind"] == "role":  # every role run leaves its report text (roleStep)
		return (LAST_REPORT,) + ROLE_PRODUCES.get(node.get("role"), ())
	return KIND_PRODUCES.get(node["kind"], ())


def dataReasons(bp, nodes, routes):
	"""Every state key a node needs is an input of the blueprint or is produced on every path before it: a node reached from start
	without passing a producer of the key (a node of the key's producing kind) is a reason. Several producers on different
	branches (one per gate chain) are fine: every path passes one of them."""
	inputs = set(bp.get("inputs", []))
	reached = reachableFrom(bp["start"], routes)
	reasons = []
	for nodeId, node in nodes.items():
		if nodeId not in reached or node["kind"] not in KIND_KEYS:
			continue
		for key in needsOf(node):
			if key in inputs:
				continue
			producers = {other for other, other_node in nodes.items() if key in producesOf(other_node)} - {nodeId}
			if nodeId in reachableFrom(bp["start"], routes, avoid=producers):
				reasons.append(f"node {nodeId} needs state {key}: no input and no node before it on every path produces it "
					"(list it in inputs, or add the node that produces it before this one)")
	return reasons


def semanticReasons(bp):
	nodes, reasons = indexNodes(bp)
	for node in bp["nodes"]:
		reasons += nodeReasons(node, nodes)
	reasons += edgeReasons(bp, nodes)
	routes = routesOf(bp, nodes)
	reasons += coverageReasons(nodes, routes)
	if bp["start"] in nodes:
		reached = reachableFrom(bp["start"], routes)
		reasons += [f"node {nodeId} cannot be reached from start" for nodeId in nodes if nodeId not in reached]
		reasons += requirementReasons(nodes, routes, bp["start"])
		reasons += endReasons(nodes, routes, bp["start"])
		reasons += dataReasons(bp, nodes, routes)
	reasons += loopReasons(nodes, routes)
	return reasons


def check(bp):
	"""Returns the blueprint when it is valid; raises BlueprintError with every reason otherwise."""
	schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
	reasons = [f"schema: {error}" for error in schemaErrors(bp, schema, schema)]
	if not reasons:
		reasons = semanticReasons(bp)
	if reasons:
		raise BlueprintError(reasons)
	return bp


def loadBlueprint(path=FEATURE_FLOW_PATH):
	return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


# --- the outcomes of the factories' updates ---

def mergeDicts(current, update):
	return {**(current or {}), **(update or {})}


class BlueprintState(TypedDict, total=False):
	role_budgets: dict  # resolved once at start and retained in the LangGraph checkpoint
	trace: Annotated[list, operator.add]  # the node ids run, in order
	results: Annotated[dict, mergeDicts]  # node id -> its role header, or its gate or commit result
	counts: Annotated[dict, mergeDicts]  # node id -> its visits (count), its run of blocks, refusals or CHECKPOINTs (limited)
	approved: Annotated[dict, mergeDicts]  # role node id -> True once that role has reported VERDICT APPROVE (sticky)
	role_runs: int  # the role runs of this run: the factories' round (failed_rounds), so each run has its own evidence
	judge_queue: dict  # the fixes a flow-judge decision queued and not yet dispatched: {"items": [qa|developer, ...]}
	todos: Annotated[list, operator.add]  # the TODO lines of judged decisions, kept as the judge wrote them
	last: dict  # the node that just ran and its outcome: the next edge is taken on it
	last_report: str  # the report text (BODY) of the last role run: a flow-judge decides it (materialOf)
	judge_answers: str  # the judge's answers to the open questions, for the planner's next run only (roleStep clears it)
	role_guard_outcome: str  # clean, notice, alert or error of a guarded role's compare (qa, developer)
	role_guard_reminders: list
	role_snapshot: dict  # the guarded role's checkout state before its run (role_guard.makeSnapshotNode)
	merged: bool
	decision: Any
	person_decision: str  # the person's answer to the stop, for the stuck role (cleared once that role ran)
	stuck_return: str  # the node a stop's answer returns to (interruptStep)
	last_node: str  # the node that ran last (a merge approval reads the held local merge)
	person_review_lifted: dict  # the held content the person approved (merge_checks.personReviewOf)
	main_dir: str  # the main checkout (the queue, the todo record, the finish)
	topic: str
	target: str  # the target branch argument of create_worktree (absent or empty: the configured one)
	create_status: str
	plan_status: str
	verify_planned: bool
	verifier_planned: bool
	merge_status: str
	merge_commit: str
	merge_rerun_count: int
	flow_mode: str
	facts_error: str
	head: str
	main_branch: str
	target_contained: bool
	worktree_dirty: bool
	changed_paths: list
	changed_since_review: list
	held_paths: list
	held_blobs: dict
	added_urls: list
	quality_config: dict
	already_merged: dict
	finish_status: str
	branch_cleanup_hint: str
	cost_status: str
	cost_message: str
	todo_status: str
	followup_items: Annotated[list, mergeItemsByKey]  # the reviewer's follow-ups and the judge's todo lines (decided items)
	equivalent_mutants: Annotated[list, mergeItemsByKey]  # the survivors the flow judge judged indistinguishable (key, file, line, kind, reason)
	followup_outcome: str
	followup_judge_calls: int
	review_mutation: dict  # the review-mutant gate's result (status, message, survivors)
	deferred_items: list  # the todo items a blocked role's judge deferred in this run (a second deferral of one stops)
	# the inputs a run starts with (the blueprint's inputs)
	run: str
	cwd: str
	plan: str  # the feature plan path, relative to the worktree
	protected_plan: str  # absolute worktree path copied from the owner-authored main topic plan
	plan_fingerprint: str  # SHA-256 of the copied plan bytes, held in the trusted checkpoint
	test_plan: str  # the test plan path, relative to the worktree
	branch: str
	# the factories' updates
	message: str
	gate: dict
	sessions: Annotated[dict, mergeDicts]  # role -> the CLI session id its last run printed
	qa_outcome: str
	qa_planner_outcome: str
	spec_review_outcome: str
	flow_judge_outcome: str
	review_outcome: str
	findings: list
	review_head: str
	review_mutants: list
	review_count: int
	verifier_outcome: str
	verify_outcome: str  # the verify gate's status: pass, block, error or skipped (merge_checks reads it)
	inferred_spec: str  # the code reviewer's inferred spec file (its approval writes it; the verifier reads it)
	commit: str
	commit_status: str
	checked_head: str
	static_facts: str
	coverage_report: str
	coverage_seconds: float
	coverage_workers: int
	coverage_missing: list
	coverage_derives_targets: bool
	coverage_command_hint: str
	coverage_measured: bool
	coverage_reason: str
	tests_passed: bool
	red_check_files: list
	red_check_cases: list
	red_check_passing: list
	mutation_survivors: list


def roleStatusOf(role, header, update):
	"""The STATUS a role outcome reads. A role whose factory judges its report (VERDICT_KEYS) is read through that verdict: a
	failed verdict is an error whatever the header says, except BLOCKED and CHECKPOINT, which keep their own outcome; a passed
	verdict with no STATUS line is DONE (a flow-judge report has none). Any other role reads its header's STATUS."""
	status = header.get("STATUS")
	verdictKey = VERDICT_KEYS.get(role)
	if verdictKey is None or verdictKey not in update or status in (STATUS_BLOCKED, STATUS_CHECKPOINT):
		return status
	if update[verdictKey] == ERROR_VERDICT:
		return ERROR_STATUS
	return status or STATUS_DONE


def roleOutcome(nodeId, status, limit, state):
	"""(outcome, counts update) of a role's STATUS: BLOCKED is blocked; a CHECKPOINT of a limited role is checkpoint
	while its run of CHECKPOINTs is within the limit, else exhausted (any other CHECKPOINT is other); DONE is done; any
	other STATUS, a missing one included, is other (an error path that goes to needs-decision, never a silent pass)."""
	if status == STATUS_BLOCKED:
		return "blocked", {}
	if status == STATUS_CHECKPOINT and limit is not None:
		run = (state.get("counts") or {}).get(nodeId, 0) + 1
		return ("checkpoint" if run <= limit else "exhausted"), {nodeId: run}
	if status == STATUS_DONE:
		return "done", {}
	return "other", {}


def gateOutcome(status, run, limit):
	"""pass and skipped are a pass (as minor_fix GATE_FANOUT), which resets the run of blocks; block counts against the
	limit; any other status, a missing one included, is error."""
	if status in ("pass", "skipped"):
		return "pass", 0
	if status != "block":
		return "error", run
	if limit is None:
		return "block", run
	run += 1
	return ("exhausted" if run > limit else "block"), run


def commitStatusOutcome(commitStatus):
	"""A commit node's status as the commit outcome: committed; nothing to commit is a refusal of the round; anything else is error."""
	if commitStatus == "committed":
		return "committed"
	if commitStatus == COMMIT_NOTHING:
		return "refused"
	return "error"


def commitOutcome(status, run, limit):
	if status == "committed":
		return "committed", 0
	if status != "refused":
		return "error", run
	if limit is None:
		return "refused", run
	run += 1
	return ("exhausted" if run > limit else "refused"), run


def survivorsTextOf(state):
	"""The survivors of the latest mutation run and of the reviewer's mutants, as the mutation block text ("" when none)."""
	items = list(state.get("mutation_survivors") or []) + list((state.get("review_mutation") or {}).get("survivors") or [])
	return mutation_gate.blockMessage(items) if items else ""


def materialOf(state, decision=None):
	"""The material a flow-judge decides from: the state message, else the gate's message, else the no-reason text (as minor_fix
	judgeNode). A route decision also reads the survivors of the gates (the approval routes them), and a route with no
	survivors reads none."""
	gateMessage = (state.get("gate") or {}).get("message", "")
	parts = [state.get("message") or gateMessage, state.get(LAST_REPORT, "")]  # the trigger's text, then the report it judges
	if decision == "route":
		parts.append(survivorsTextOf(state))
	return "\n".join(part for part in parts if part) or config.driverValue("driver_minor_fix_no_reason_text")


def judgeDecisionsOf(header):
	"""A flow-judge report's DECISION lines: read from its body (parseHeader reads the header block only), else its DECISION key."""
	if BODY_KEY in header:
		return decisionsOf(textOf(header))
	value = header.get("DECISION")
	if value is None:
		return []
	return [value] if isinstance(value, str) else [str(line) for line in value]


def runView(state, **extra):
	"""The state a factory sees: its round is the role run count of this run (the evidence and commit identity)."""
	return {**state, "failed_rounds": state.get("role_runs", 0), **extra}


class RoleGuard:
	"""The role guard of a qa or developer role (role_guard.py, as minor_fix wires it): the snapshot before the role's run,
	the compare after it. A guard alert or error makes the run blocked (the message carries the findings)."""

	def __init__(self, role, runner):
		self.snapshot = role_guard.makeSnapshotNode(runner)
		self.compare = role_guard.makeCompareNode(role, runner)


def roleStep(nodeId, role, fn, limit, decision=None, guard=None):
	"""A role node: the factory's update with its report as the header. A flow-judge node gets the decision kind and material.
	A guarded role (guard: a RoleGuard) is compared before and after its run; an alert or error is blocked. Every role run
	keeps its report text as last_report, and clears judge_answers (the planner's next run takes them once)."""
	def step(state):
		snapshot = guard.snapshot(state) if guard is not None else {}
		runState = {**state, **snapshot}
		extra = {"decision_kind": decision, "message": materialOf(state, decision)} if decision is not None else {}
		update = dict(fn(runView(runState, **extra)))
		header = dict(update.pop("report", None) or {})
		if role == JUDGE_ROLE:
			header["DECISION"] = judgeDecisionsOf(header)
		outcome, counts = roleOutcome(nodeId, roleStatusOf(role, header, update), limit, state)
		guardKeys = {}
		if guard is not None:
			verdict = guard.compare(runState)
			guardKeys = {"role_guard_outcome": verdict["role_guard_outcome"],
				"role_guard_reminders": verdict["role_guard_reminders"]}
			if verdict["role_guard_outcome"] not in (role_guard.CLEAN, role_guard.NOTICE):
				outcome, counts, update["message"] = "blocked", {}, verdict["message"]
		if outcome == "blocked" and not update.get("message"):
			update["message"] = textOf(header)  # the blocked report is the judge's material (flow_judge's error text is not)
		approved = {nodeId: True} if header.get("VERDICT") == "APPROVE" else {}
		return {**update, **snapshot, **guardKeys, **stepOutcome(nodeId, outcome), "results": {nodeId: header},
			"counts": counts, "approved": approved, "role_runs": state.get("role_runs", 0) + 1,
			LAST_REPORT: textOf(header), "judge_answers": None, "person_decision": ""}

	return step


def gateStep(nodeId, fn, limit):
	"""A gate node: its factory's update, the outcome from the gate's status with the run of blocks counted against the limit."""
	def step(state):
		update = dict(fn(state))
		gate = dict(update.get("gate") or {})
		outcome, run = gateOutcome(gate.get("status"), (state.get("counts") or {}).get(nodeId, 0), limit)
		return {**update, **stepOutcome(nodeId, outcome), "results": {nodeId: gate}, "counts": {nodeId: run}}

	return step


def commitStep(nodeId, fn, limit):
	"""A commit node: its factory's update, the outcome from commit_status with the run of refusals counted against the limit."""
	def step(state):
		update = dict(fn(runView(state)))
		outcome, run = commitOutcome(commitStatusOutcome(update.get("commit_status")),
			(state.get("counts") or {}).get(nodeId, 0), limit)
		return {**update, **stepOutcome(nodeId, outcome), "results": {nodeId: update.get("commit_status")},
			"counts": {nodeId: run}}

	return step


def redCasesStep(nodeId, fn):
	"""The red-cases node: cases when qa's change adds or changes a test, else empty."""
	def step(state):
		update = dict(fn(state))
		return {**update, **stepOutcome(nodeId, "cases" if update.get("red_check_cases") else "empty")}

	return step


def routeStep(nodeId, node):
	source, field, cases, default = node["from"], node["field"], node["cases"], node["default"]

	def step(state):
		header = (state.get("results") or {}).get(source) or {}
		value = str(header.get(field) or "")
		outcome = default
		for key, target in cases.items():
			if value == key or value.startswith(key + " "):
				outcome = target
				break
		return stepOutcome(nodeId, outcome)

	return step


def stateRouteStep(nodeId, node):
	"""A route on a state key: its value is "" (the case "") when the key is empty or missing, else "set" (any other case key
	matches nothing else but the default). Used where the decision reads the state, not a role's header."""
	key, cases, default = node["state"], node["cases"], node["default"]

	def step(state):
		value = "set" if state.get(key) else ""
		outcome = default
		for caseKey, target in cases.items():
			if value == caseKey:
				outcome = target
				break
		return stepOutcome(nodeId, outcome)

	return step


def countStep(nodeId, limit, afterLimit=None, approvedBy=None):
	"""Visits against limit; once approvedBy has reported APPROVE (and afterLimit is set) they count apart against afterLimit.
	A visit after a blocked role's report names that role as stuck_return: a deferred todo returns to it."""
	def step(state):
		approved = bool(approvedBy) and bool((state.get("approved") or {}).get(approvedBy))
		key, cap = (f"{nodeId}/approved", afterLimit) if approved and afterLimit is not None else (nodeId, limit)
		visits = (state.get("counts") or {}).get(key, 0) + 1
		outcome = "under" if visits <= cap else "over"
		last = state.get("last") or {}
		blocked = {"stuck_return": last["node"]} if last.get("outcome") == "blocked" else {}
		return {**stepOutcome(nodeId, outcome), "counts": {key: visits}, **blocked}

	return step


def stepOutcome(nodeId, outcome):
	return {"trace": [nodeId], "last": {"node": nodeId, "outcome": outcome}, LAST_NODE: nodeId}


def stepOutcomeOf(name, update):
	"""The outcome of a step from its factory's update: the step's own state value when that is one of its outcomes, else error.
	The flow mode is local or pr (none otherwise); facts is ok when it read no error; a follow-up's verdict names its outcome."""
	if name == "facts":
		return "error" if update.get("facts_error") else "ok"
	if name == "flow_mode":
		return {LOCAL_MODE: "local", PR_MODE: "pr"}.get(update.get("flow_mode"), "none")
	if name == "review_followups":
		return {CLEAR: "clear", MUST_FIX: "must_fix", ASK_USER: "ask_user"}.get(update.get("followup_outcome"), "error")
	value = update.get(STEP_VALUE_KEYS[name])
	return value if value in STEPS[name][0] else "error"


def lifeStep(nodeId, name, fn):
	"""A driver step (STEPS): its factory's update and its outcome. A merge that landed (local merge or PR merge) sets merged. A
	follow-up's must-fix lines are the decision lines of this step (its results), which the queue after it reads."""
	def step(state):
		update = dict(fn(state))
		if name in ("local_merge", "pr_wait") and update.get("merge_status") == merge_origin_node.MERGED:
			update["merged"] = True
		results = {nodeId: {"DECISION": update.pop("decision_lines")}} if "decision_lines" in update else {}
		return {**update, "results": results, **stepOutcome(nodeId, stepOutcomeOf(name, update))}

	return step


def reviewMutantStepFn(gate):
	"""reviewMutantGateNode as a gate: its status is the gate's, its message the block's text (review_mutation keeps the result)."""
	def fn(state):
		update = gate(state)
		result = update["review_mutation"]
		status, message = result["status"], result.get("message", "")
		return {"gate": {"name": "review-mutant", "status": status, "message": message}, "review_mutation": result,
			"message": message if status in ("block", "error") else ""}

	return fn


def queueWrap(node, queueOf, flowModeOf, enter, leave):
	"""node, run in the merge queue of local mode (minor_fix's queuedNode and leavingQueue): a merge-stage node waits its turn
	before it runs, and a stop or the finish leaves the queue before it runs. Any other mode runs node at once."""
	def run(state):
		if flowModeOf(state["cwd"]) != LOCAL_MODE:  # only local mode has a merge queue
			return node(state)
		if enter:
			queueOf(state).waitForTurn(state["run"], state.get("topic") or state.get("branch") or state["run"])
		if leave:
			queueOf(state).leave(state["run"])
		return node(state)

	return run


def returnNodeOf(stuck):
	"""The node a stop's answer returns to: the node the run stopped at (its last node), or the local merge's merge."""
	return RETURN_NODES.get(stuck, stuck)


def interruptStep(nodeId, node, nodes):
	"""A stop: waits for the person (interruptNode), then sets what the answer does: the words for the stuck node's role (a role
	gets them in its prompt), the counts reset (every stop that comes again asks again), the return to the stuck node, and, for
	a held local merge the person approved, the held review lifted (merge_checks.personReviewOf)."""
	inner = interruptNode(node["interrupt"])

	def step(state):
		update = inner(state)
		decision = update.get("decision")
		stuck = (state.get("last") or {}).get("node", "")
		stuckRole = nodes.get(stuck, {}).get("kind") == "role"
		lifted = {merge_checks.PERSON_REVIEW_KEY: merge_checks.personReviewOf(state)} \
			if stuck == "local_merge" and decision == REVIEW_APPROVAL else {}
		return {"decision": decision, "person_decision": decision if stuckRole else "",
			"counts": {key: 0 for key in state.get("counts") or {}}, "stuck_return": returnNodeOf(stuck), **lifted}

	return step


def returnOf(state):
	return state["stuck_return"]


def decisionLines(value):
	"""A role's DECISION values: one string, or a list of lines (each line of the judge's report, in order)."""
	if value is None:
		return []
	if isinstance(value, str):
		value = [value]
	return [str(line).strip() for line in value if str(line).strip()]


def entryOutcome(node, lines):
	"""(outcome, queued fix roles, todos) of a judge's decision lines, as flow_decisions.py judgeDecision: any ask-user
	line stops; with no line at all the flow stops; answer lines go to "answer" when the entry has one; every must-fix
	line is queued in order (a malformed one stops); todo lines are recorded whatever the verdict (todos, returned here and
	kept in the state). With no fix: nothing (a wrapup needs its lines to be none or todo, as judge-approve does, else it stops)."""
	parts = [(line.partition(" ")[0].lower(), line.partition(" ")[2].strip()) for line in lines]
	todos = [line for line in lines if line.partition(" ")[0].lower() == "todo"]
	if not parts or any(kind == "ask-user" for kind, _ in parts):
		return "stop", [], []
	if "answer" in node and any(kind == "answer" for kind, _ in parts):
		return node["answer"], [], todos
	fixes = []
	for kind, rest in parts:
		if kind != "must-fix":
			continue
		role, _, body = rest.partition(" ")
		if role.lower() not in FIX_ROLES or not body.strip():
			return "stop", [], todos
		fixes.append(role.lower())
	if not fixes:
		if node.get("nothing") == "wrapup" and any(kind not in ("none", "todo") for kind, _ in parts):
			return "stop", [], todos
		return node.get("nothing", "stop"), [], todos
	ordered = sorted(fixes, key=lambda role: role != "qa")  # the test gaps first: qa, then the developer (stable within a role)
	return ordered[0], ordered[1:], todos


def answersTextOf(lines):
	"""The judge's answer lines as the planner reads them, one "- <answer>" line each (flow_decisions.py answersStep:172-176)."""
	return "\n".join(f"- {rest.strip()}" for kind, _, rest in (line.partition(" ") for line in lines) if kind.lower() == "answer")


def overruledUpdateOf(state, lines):
	"""The update of a findings review the flow judge overruled (none or todo, the run goes on): its note in followup_items
	(todo_node writes it at the finish and names it in the final message) and the review's outcome, which the merge check
	reads as a review that may merge."""
	header = (state.get("results") or {}).get("code_review") or {}
	finding = config.driverValue("driver_review_findings_text").format(qa=header.get("FIX-QA", "none"),
		developer=header.get("FIX-DEVELOPER", "none"))
	item = todo_node.overruledItemOf(finding, list(lines), state.get("review_count", 0), todayText())
	return {"followup_items": [item], "review_outcome": config.driverValue("driver_review_overruled_outcome")}


def queueStep(nodeId, node):
	"""An entry (from a flow-judge or a follow-up step) queues the judge's fixes and dispatches the first; a pop dispatches the
	next queued fix, or takes its done outcome when none is left. Each fix's dispatch returns here, so the fixes run one at a
	time. The entry records the todo lines of its verdict in todos, whatever the verdict."""
	def step(state):
		if "from" not in node:
			pending = list((state.get("judge_queue") or {}).get("items") or [])
			if not pending:
				return {**stepOutcome(nodeId, node.get("done", "stop")), "judge_queue": None}
			return {**stepOutcome(nodeId, pending[0]), "judge_queue": {"items": pending[1:]}}
		lines = decisionLines((state.get("results") or {}).get(node["from"], {}).get("DECISION"))
		outcome, queued, todos = entryOutcome(node, lines)
		update = {**stepOutcome(nodeId, outcome), "judge_queue": {"items": queued} if outcome in FIX_ROLES else None,
			"todos": todos}
		if node.get("from") == "judge_route" and outcome == node.get("nothing"):  # judge_route runs only on a findings review
			update.update(overruledUpdateOf(state, lines))
		if "answer" in node and outcome == node["answer"]:
			update["judge_answers"] = answersTextOf(lines)
		if node.get("deferred") and outcome == node.get("nothing", "stop") and lines and all(
				line.partition(" ")[0].lower() == "todo" for line in lines):
			texts = [line.partition(" ")[2].strip() for line in lines]
			seen = list(state.get("deferred_items") or [])
			if not any(text in seen for text in texts):  # a todo the blocked role already had deferred: the person decides
				update.update({**stepOutcome(nodeId, "deferred"), "deferred_items": seen + texts,
					"person_decision": config.driverValue("driver_blueprint_deferred_text").format(items="; ".join(texts))})
		return update

	return step


# --- the real nodes: each blueprint node's factory, built from the dependencies ---

class Builder:
	"""The real node of each role, gate, commit, red-cases and step node, from the driver's factories. deps (all optional; the
	production call passes evidenceDir and mainDir, and the tests inject fakes):
	- nodes: {node id: callable(state) -> the factory's update}, replacing that node's factory (tests only);
	- adapter: a role runner (default adapter.productionRunner());
	- evidenceDir: the directory of the role evidence, the static facts file and the coverage report (required);
	- mainDir: the main checkout, whose quality file gives the crap limits (required by a crap-gate node unless crapJudge is given);
	- crapJudge: (factsPath, coveragePath, missing, derivesTargets, commandHint) -> a crap result;
	- scanners: {static, coverage, red, mutation, security, review-mutant} -> the scanner of that gate (default: the minor-fix language);
	- budgets: {role: usd} (default: budgets.roleBudgets);
	- baseRef, holdRoot: the code reviewer's base ref and plans hold directory (default: home.json);
	- git: the git runner of the commit and coverage nodes (default git.git);
	- the worktree life (the steps and the merge): createRunner, mergeOriginRunner, factsRunner, localRunner, finishRunner
	  (the runners of their scripts, default the real ones), fetch, flowMode (the origin fetch and the flow mode of the create,
	  merge and finish steps), baseRefOf (merge_origin's ref reader), flowModeOf (cwd -> "local", "pr" or None), committedSource
	  (the merge stage's change source), clock (the follow-up dates), mergeQueue (the main checkout's merge queue).
	"""

	def __init__(self, deps):
		self.deps = deps
		self.overrides = deps.get("nodes", {})
		self.scanners = deps.get("scanners", {})
		self.language = config.driverValue("driver_minor_fix_coverage_language")
		self.gitRunner = deps.get("git", git.git)
		self._adapter = None
		self._budgets = None
		self._source = None

	def required(self, name, why):
		value = self.deps.get(name)
		if value is None:
			raise BlueprintError([f"compile needs deps[{name!r}]: {why}"])
		return value

	def runner(self):
		if self._adapter is None:
			self._adapter = self.deps.get("adapter") or productionRunner()
		return self._adapter

	def budgetOf(self, role):
		if self._budgets is None:
			self._budgets = roleBudgets(self.deps.get("budgets"))
		return self._budgets[role]

	def evidenceDir(self):
		return self.required("evidenceDir", "the directory of the role evidence and the gate files")

	def factsFile(self):
		return os.path.join(self.evidenceDir(), config.driverValue("driver_minor_fix_facts_file_name"))

	def coverageReport(self):
		return os.path.join(self.evidenceDir(), config.driverValue("driver_minor_fix_coverage_file_name"))

	def scanner(self, name, default):
		return self.scanners.get(name) or default

	def flowModeOf(self):
		return self.deps.get("flowModeOf") or flowModeReader

	def queueOf(self):
		if "mergeQueue" in self.deps:
			return lambda state: self.deps["mergeQueue"]
		return lambda state: merge_queue.queueOfMain(state["main_dir"])

	def mergeSource(self):
		if self._source is None:
			self._source = self.deps.get("committedSource") or change_source.CommittedSource(
				lambda cwd: merge_origin_node.mergedRefOf(cwd, self.deps.get("baseRefOf")))
		return self._source

	def fn(self, nodeId, node):
		"""The callable(state) -> update of one node, or None for a node kind with no factory (routes, counts, queues, interrupts)."""
		if nodeId in self.overrides:
			return self.overrides[nodeId]
		kind = node["kind"]
		if kind == "role":
			return self.roleFn(node["role"])
		if kind == "gate":
			return self.gateFn(node["gate"])
		if kind == "commit":
			return scriptCommitNode(self.gitRunner, nodeId, node["commit_kind"])
		if kind == "red-cases":
			return redCasesNode(self.extensions())
		if kind == "step":
			return self.lifeFn(node["step"])
		if kind == "merge":
			return self.lifeFn("merge")
		return None

	def guardOf(self, nodeId, node):
		"""The RoleGuard of a guarded role node (its "guard"), or None. A node replaced by deps["nodes"] (tests) has no guard:
		the guard wraps the real factory only."""
		if nodeId in self.overrides or node["kind"] != "role" or node.get("role") not in GUARD_ROLES:
			return None
		return RoleGuard(node["role"], self.gitRunner)

	def roleFn(self, role):
		evidence = self.evidenceDir()
		runner, budget = self.runner(), self.budgetOf(role)
		if role == "qa":
			return qaNode(runner, evidence, budget)
		if role == "qa-planner":
			return qaPlannerNode(runner, evidence, budget)
		if role == "spec-reviewer":
			return specReviewerNode(runner, evidence, budget)
		if role == JUDGE_ROLE:
			return flowJudgeNode(runner, evidence, budget, clock=self.clock())
		if role == "code-reviewer":
			return codeReviewerNode(runner, evidence, budget, baseRef=self.deps.get("baseRef"),
				holdRoot=self.deps.get("holdRoot"), specPath=self.deps.get("inferredSpecPath") or inferredSpecPathOf)
		if role == "verifier":
			return verifierNode(runner, evidence, budget)
		if role == "investigator":
			return investigatorNode(runner, evidence, budget)
		if role == "developer":
			return roleNode("developer", runner, evidence, budget, developerPromptOf)
		raise BlueprintError([f"no factory for role {role!r}"])

	def clock(self):
		return self.deps.get("clock") or todayText

	def gateFn(self, gate):
		if gate == "static-gate":
			factsFile = self.factsFile()
			scan = self.scanner("static", lambda cwd: static_gate.scanStatic(cwd, factsFile=factsFile))
			return staticBranchNode(scan, factsFile)  # staticGateNode, with the scanner's status on the gate (an error never blocks)
		if gate == "coverage-gate":
			report, language = self.coverageReport(), self.language
			scan = self.scanner("coverage", lambda cwd: coverage_gate.scanChanges(cwd, language, report))
			return coverageGateNode(scan, runner=self.gitRunner)
		if gate == "red-check":
			scan = self.scanner("red", redScannerOf(self.language))
			return redCheckNode(scan, baseRef=self.deps.get("baseRef"))
		if gate == "crap-gate":
			return crapGateNode(self.crapJudge())
		if gate == "mutation":
			return mutation_gate.skippingJudged(mutationGateNode(self.scanner("mutation", mutationScannerOf(self.language))))
		if gate == "security-gate":
			return securityGateNode(self.scanner("security", security_gate.scanChanges))
		if gate == "verify":
			scan = self.scanner("verify", lambda state: verify_gate.scanVerify(state["cwd"], state["topic"], state["run"], state["main_dir"]))
			return verify_gate.verifyGateNode(scan)
		if gate == "review-mutant":
			scan = self.scanner("review-mutant", reviewMutantScannerOf(self.language))
			return reviewMutantStepFn(mutation_gate.skippingJudged(reviewMutantGateNode(scan)))
		raise BlueprintError([f"no factory for gate {gate!r}"])

	def lifeFn(self, name):
		"""The factory of a worktree-life step (STEPS) or of the merge node ("merge"): the minor-fix graph's own factories."""
		fetch, flowMode, flowModeOf = self.deps.get("fetch"), self.deps.get("flowMode"), self.flowModeOf()
		if name == "create_worktree":
			return create_worktree_node.makeCreateWorktreeNode(self.deps.get("createRunner"), fetch, flowMode)
		if name == "plan_setup":
			return worktree_life.makePlanNode()
		if name == "flow_mode":
			return worktree_life.makeModeNode(flowModeOf)
		if name == "facts":
			return local_merge_node.makeFactsNode(self.deps.get("factsRunner"))
		if name == "local_merge":
			return planGuard(local_merge_node.makeMergeNode(self.deps.get("localRunner"), flowModeOf), "merge_status", local_merge_node.ERROR)
		if name == "pr_wait":
			return worktree_life.prWaitNode
		if name == "finish_worktree":
			return planGuard(finish_worktree_node.makeFinishWorktreeNode(self.deps.get("finishRunner"), fetch, flowMode,
				recorder=run_cost.recordRun), "finish_status", finish_worktree_node.ERROR)
		if name == "todo_write":
			return todo_node.makeTodoNode()
		if name == "review_followups":
			return self.followUpFn()
		if name == "merge":
			return worktree_life.mergeOriginStage(merge_origin_node.makeMergeOriginNode(self.deps.get("mergeOriginRunner") or git.git,
				self.deps.get("baseRefOf"), fetch, flowMode))
		raise BlueprintError([f"no factory for step {name!r}"])

	def followUpFn(self):
		"""The reviewer's follow-up items judged by followUpNode (minor_fix's review_followups): a must-fix's lines become the
		step's decision lines, which the queue after it dispatches to qa or the developer."""
		judge = flowJudgeNode(self.runner(), self.evidenceDir(), self.budgetOf(JUDGE_ROLE), clock=self.clock())
		node = followUpNode(judge, config.driverValue("driver_minor_fix_followup_judge_calls_max_count"), self.clock())

		def fn(state):
			update = dict(node(state))
			if update.get("followup_outcome") == MUST_FIX:
				update["decision_lines"] = [line[len("DECISION: "):] for line in (update.get("message") or "").splitlines()
					if line.startswith("DECISION: ")]
			return update

		return fn

	def crapJudge(self):
		judge = self.deps.get("crapJudge")
		if judge is not None:
			return judge
		mainDir = self.required("mainDir", "the main checkout whose quality file gives the crap limits")
		ccnMax, crapMax, markerMax = crap_gate.limitsOf(mainDir)
		return lambda facts, coverage, missing, derivesTargets, commandHint: crap_gate.judgeCrap(
			facts, coverage, ccnMax, crapMax, markerMax, missing, derivesTargets, commandHint)

	def extensions(self):
		profile = config.loadJson("home.json")["toolchains"]["languages"].get(self.language, {})
		return profile.get("extensions", [])

	def staged(self, node, step):
		"""step, with the merge queue around it: a merge-stage node (and the merge) waits its turn in local mode; a stop and the
		finish leave the queue first."""
		enter = bool(node.get("merge_stage")) or node["kind"] == "merge"
		leave = node["kind"] == "interrupt" or (node["kind"] == "step" and node["step"] in LEAVE_QUEUE_STEPS)
		if not enter and not leave:
			return step
		return queueWrap(step, self.queueOf(), self.flowModeOf(), enter, leave)


def stepFor(node, builder, nodes):
	"""The LangGraph step of one node (its factory, its outcomes, its queue and merge-stage wrappers). nodes: every node by id."""
	nodeId, kind = node["id"], node["kind"]
	limit = limitValue(node["limit"]) if "limit" in node else None
	if kind == "role":
		fn = builder.fn(nodeId, node)
		if node["role"] == JUDGE_ROLE:
			step = roleStep(nodeId, node["role"], fn, limit, decision=node["decision"], guard=builder.guardOf(nodeId, node))
		else:
			step = roleStep(nodeId, node["role"], fn, limit, guard=builder.guardOf(nodeId, node))
	elif kind == "gate":
		fn = builder.fn(nodeId, node)
		if node.get("merge_stage"):
			fn = committedNode(builder.mergeSource(), fn)  # the merge stage's gates read the committed merge, not the worktree
		step = gateStep(nodeId, fn, limit)
	elif kind == "commit":
		step = commitStep(nodeId, builder.fn(nodeId, node), limit)
	elif kind == "red-cases":
		step = redCasesStep(nodeId, builder.fn(nodeId, node))
	elif kind == "route":
		step = stateRouteStep(nodeId, node) if "state" in node else routeStep(nodeId, node)
	elif kind == "count":
		afterLimit = limitValue(node["after_approve"]) if "after_approve" in node else None
		step = countStep(nodeId, limit, afterLimit, node.get("approved_by"))
	elif kind == "interrupt":
		step = interruptStep(nodeId, node, nodes)
	elif kind == "queue":
		step = queueStep(nodeId, node)
	else:  # a step, or the merge node
		step = lifeStep(nodeId, node.get("step", "merge"), builder.fn(nodeId, node))
	return builder.staged(node, step)


def routeOutcome(state):
	return state["last"]["outcome"]


def deferredOutcome(state):
	"""A deferred queue's route: a deferral goes back to the node that was blocked (stuck_return); any other outcome as it is."""
	outcome = state["last"]["outcome"]
	if outcome == "deferred":
		return RETURN_PREFIX + (state.get("stuck_return") or "")
	return outcome


def endOf(target):
	return END if target == END_TARGET else target


def inferredSpecPathOf(state):
	"""Where the code reviewer writes its inferred spec: the topic's own temp directory (the reviewer's landlock allows it)."""
	return os.path.join(topic_tmp.ownTmpDir(state["topic"]), config.driverValue("driver_inferred_spec_name"))


def compile(bp, checkpointer=None, deps=None):
	"""The LangGraph graph of a valid blueprint, every node the driver's own factory (see Builder for deps). The production call
	passes deps with evidenceDir and mainDir only. Raises BlueprintError when the blueprint is refused or a dependency is missing."""
	check(bp)
	nodes = {node["id"]: node for node in bp["nodes"]}
	routes = routesOf(bp, nodes)
	builder = Builder(deps or {})
	graph = StateGraph(BlueprintState)
	for nodeId, node in nodes.items():
		graph.add_node(nodeId, stepFor(node, builder, nodes))
	graph.add_edge(START, bp["start"])
	stops = [nodeId for nodeId, node in nodes.items() if node["kind"] == "interrupt"]
	for nodeId, node in nodes.items():
		if node["kind"] == "interrupt":  # a stop returns to the node it stopped at (interruptStep sets stuck_return)
			graph.add_conditional_edges(nodeId, returnOf, {target: target for target in nodes if target not in stops})
		else:
			if node["kind"] == "queue" and node.get("deferred"):
				mapping = {outcome: endOf(target) for outcome, target in routes[nodeId].items() if target != RETURN_TARGET}
				mapping.update({RETURN_PREFIX + target: target for target in nodes if target not in stops})
				graph.add_conditional_edges(nodeId, deferredOutcome, mapping)
			else:
				graph.add_conditional_edges(nodeId, routeOutcome, {outcome: endOf(target) for outcome, target in routes[nodeId].items()})
	return graph.compile(checkpointer=checkpointer)
