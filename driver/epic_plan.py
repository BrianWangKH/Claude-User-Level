"""Validate an ordered Epic decomposition and render Feature requests without touching a checkout."""

from driver import config, plan_branch, report_json_schema


SECTIONS = {
	"objective": "Objective",
	"scope": "Scope",
	"non_goals": "Non-goals",
	"acceptance_criteria": "Observable acceptance criteria",
	"design_decisions": "Design decisions and rationale",
	"invariants": "Existing behavior to preserve",
	"integration_contract": "Integration contract",
	"dependencies": "Earlier task topics required",
	"safe_to_stop": "How to verify this change remains usable on its own",
	"risks": "Risks to investigate",
	"evidence": "Repository evidence and reuse candidates (verify against the latest checkout)",
	"open_questions": "Open questions (raise through QUESTIONS before implementation)",
}
TEXT_FIELDS = ("objective", "scope", "safe_to_stop")


def tasksSchema():
	"""The PM must address every section. Empty lists distinguish no known items from omitted sections."""
	text = {"type": "string", "pattern": r"\S"}
	fields = {"branch": text}
	for key in SECTIONS:
		if key in TEXT_FIELDS:
			fields[key] = text
		else:
			fields[key] = {"type": "array", "items": text, "minItems": int(key == "acceptance_criteria")}
	return {"type": "array", "minItems": 1, "items": {"type": "object", "properties": fields,
		"required": list(fields), "additionalProperties": False}}


def sectionLines(value, label):
	"""Keep technical examples literal. Indentation protects both Markdown and line-based heading readers."""
	items = [value] if isinstance(value, str) else value
	if not items:
		return ["None."]
	lines = []
	for item in items:
		parts = item.splitlines()
		if any(part.startswith(label) for part in parts):
			raise ValueError("a task field cannot declare a branch")
		prefix = "" if isinstance(value, str) else "- "
		lines.extend([prefix + parts[0], *("  " + part for part in parts[1:])])
	if any(len(item.splitlines()) > 1 or item.lstrip().startswith(("#", "<", "`", "~", "=", "-")) for item in items):
		return ["    " + line for line in lines]
	return lines


def renderTask(task):
	label = config.driverValue("driver_plan_branch_label")
	lines = [f"{label} {task['branch']}", "", "# Feature request"]
	for key, heading in SECTIONS.items():
		lines.extend(["", f"## {heading}", ""])
		lines.extend(sectionLines(task[key], label))
	return "\n".join(lines) + "\n"


def featurePlans(tasks, *, completedTopics=()):
	"""Return topic -> Markdown in execution order. Refuse the whole batch before any task is published."""
	reason = report_json_schema.valueViolation("tasks", tasksSchema(), tasks)
	if reason:
		raise ValueError(reason)
	# Only the caller's verified integration state can satisfy dependencies outside this batch.
	completed = frozenset(completedTopics)
	plans = {}
	for task in tasks:
		branch = task["branch"]
		topic = branch.rsplit("/", 1)[-1]
		if not branch.startswith("feature/") or len(branch.splitlines()) != 1:
			raise ValueError(f"expected a feature branch, got {branch!r}")
		text = renderTask(task)
		if plan_branch.branchOf(text, topic) != branch:
			raise ValueError(f"noncanonical branch {branch!r}")
		if topic in completed:
			raise ValueError(f"already merged topic {topic}")
		if topic in plans:
			raise ValueError(f"duplicate topic {topic}")
		for dependency in task["dependencies"]:
			if dependency not in plans and dependency not in completed:
				raise ValueError(f"{topic} requires an earlier task: {dependency}")
		plans[topic] = text
	return plans
