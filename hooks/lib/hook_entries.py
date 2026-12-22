"""The hook registrations of the home settings.json, as one table: one entry per event (and matcher group), its
checks in a fixed order, and the few programs that stay registrations of their own.

hook-entry.py runs an entry (`hook-entry.py <entry>`). The `hooks` of settings.json are kept by hand (in git);
hook-entries.py --check-settings checks them against REGISTRATIONS (settingsHooks: the same events, matchers,
commands, if, async and onFailure, and a timeout at least the registration's ceiling).

An entry's steps run in the order listed, in one process:
- kind "module": function `func` of the importable module `target` (hooks/<role>/<target>.py, imported by name
  through hooks/lib/homepath.py), called with the hook input; it returns the step's output (hookio.refuse / context / warnUser) or None, or raises hookio.Answer.
- kind "program": hooks/<target> (target: <role>/<file>) with `argv`, run with the hook input on stdin and waited for (a program other
  callers start too: worker-control.py); its JSON
  output is the step's output, exit 2 a refusal with its stderr. `timeout_key` (a key of registry rules
  hook_ceilings_seconds, the same keys as the gate deadlines in home.json quality.hook_timeouts) bounds the wait
  at the ceiling; the program enforces its own deadline below it.
- kind "spawn": the same, started detached with the input on stdin and not waited for.
A step runs only for its `tools` (exact tool names; None = every tool), its `agents` (agent_type values; None =
every caller, the main session included) and, with `prompt`, only for a prompt that matches it.
On PreToolUse the first step that denies ends the entry: later steps, and their writes, never happen for a
denied call. A step's `policy`: "guard" (an exception denies the call) or
"record" (an exception warns the person once and records a hook-failed event; the other steps go on).

`replaces` names the registrations of a recorded baseline (a table the tests check, not included in the public version) that a step
or registration took over, REMOVED the ones dropped and why; a test checks that every recorded
registration is in one of them.
"""

import os
import re

HOOKS = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
HOME_ROOT = os.path.dirname(HOOKS)
ENTRY_PROGRAM = "hook-entry.py"
COMMAND = "python3 ~/.claude/hooks/{program}"  # program: its path under hooks/ (<role>/<file>, or hook-entry.py)
# The baseline's commands: the same template, every program a file name in hooks/ itself.
OLD_COMMAND = COMMAND
CEILINGS = ("rules", "hook_ceilings_seconds")  # homeconfig: the registry's outer timeouts per gate key
EVENT_ORDER = ("PreToolUse", "SubagentStart", "SubagentStop", "UserPromptSubmit", "PostToolUse", "SessionStart", "Stop")

LEGACY_REPORT_ROLES = ("qa-planner", "spec-reviewer", "qa", "developer", "code-reviewer", "flow-judge")  # as registered then
REPORT_ROLES = ("epic-pm", "epic-reviewer", "spec-planner", *LEGACY_REPORT_ROLES[1:], "hot-fix-worker")  # report-schema.json
DISPATCH = ("Agent", "Task", "SendMessage")
PLAN_TOOLS = ("Read", "Grep", "Glob", "Edit", "Write", "NotebookEdit", "Agent", "Skill")
REPO_CHECK = "python3 ~/.claude/scripts/repo-check.py --hook"
SETTINGS_SOURCE = "settings"


def old(source, event, command, matcher=None, condition=None):
	"""The id of a registration (oldIds)."""
	return f"{source} {event} {matcher or '*'} {condition or '-'} {command}"


def cmd(program, *args):
	"""A settings command: program is its path under hooks/."""
	return " ".join([COMMAND.format(program=program), *args])


def oldCmd(program, *args):
	"""A command as the recorded baseline spells it (program: a file name in hooks/ itself)."""
	return " ".join([OLD_COMMAND.format(program=program), *args])


def fm(agent):
	return f"agents/{agent}.md"


def inSettings(event, program, matcher=None, condition=None):
	return old(SETTINGS_SOURCE, event, oldCmd(program), matcher, condition)


def step(
	name,
	kind,
	target,
	replaces,
	func="check",
	policy="guard",
	tools=None,
	agents=None,
	argv=(),
	prompt=None,
	timeoutKey=None,
):
	return {
		"name": name,
		"kind": kind,
		"target": target,
		"func": func,
		"policy": policy,
		"tools": tools,
		"agents": agents,
		"argv": list(argv),
		"prompt": prompt,
		"timeout_key": timeoutKey,
		"replaces": replaces,
	}


ENTRIES = {
	"pre": {
		"event": "PreToolUse",
		"steps": [
			step(
				"merge-commit-guard",
				"module",
				"merge_commit_guard",
				[inSettings("PreToolUse", "merge-commit-guard.py", "Bash")],
				tools=("Bash",),
			),
			step(
				"pr-conflict",
				"module",
				"pr_conflict",
				[],
				tools=("Bash",),
			),
			# The commit gate, in order: the static check writes the facts file, the coverage run writes the report and its
			# state, the CRAP command reads both. Each stops the commit on block or error (gates/gate_hook.py).
			step(
				"static-gate",
				"module",
				"static_gate",
				[inSettings("PreToolUse", "crap-gate.py", "Bash", "Bash(git *)")],
				tools=("Bash",),
			),
			step("coverage-gate", "module", "coverage_gate", [], tools=("Bash",)),
			step("crap-gate", "module", "crap_gate", [], tools=("Bash",)),
			# The skill-triggered gates: each refuses the call its trigger names, with the gate's result as the reason.
			step("security-gate", "module", "security_gate", [], tools=("Bash",)),
			step("lint-gate", "module", "lint_gate", [], tools=("Bash",)),
			step(
				"mutation-scan",
				"module",
				"mutation_scan",
				[old(fm("code-reviewer"), "PreToolUse", oldCmd("mutation.py"), "Bash", "Bash(mutate-request *)")],
				tools=("Bash",),
			),
			# The two worktree steps act (they run their script outside the sandbox) and then deny; they come after the guards
			# above, so a call a guard refuses runs nothing. new-worktree is last.
			step(
				"finish-worktree",
				"module",
				"finish_worktree",
				[inSettings("PostToolUse", "finish-worktree.py", "Bash")],
				tools=("Bash",),
			),
			step(
				"new-worktree",
				"module",
				"new_worktree",
				[],
				tools=("Bash",),
			),
		],
	},
	"prompt": {
		"event": "UserPromptSubmit",
		"steps": [
			# Every prompt worker-control.py answers starts with `wt ` (its COMMAND, MERGE, QUEUE and STATUS patterns).
			step(
				"worker-control",
				"program",
				"worker/worker-control.py",
				[inSettings("UserPromptSubmit", "worker-control.py")],
				policy="record",
				prompt=r"^\s*wt\s",
			),
			step(
				"checkpoint-status",
				"module",
				"checkpoint_status",
				[inSettings("UserPromptSubmit", "checkpoint-status.py")],
				policy="record",
			),
			step(
				"wt-events",
				"module",
				"wt_events",
				[inSettings("UserPromptSubmit", "wt_events.py")],
				func="hookOutput",
				policy="record",
			),
		],
	},
}

# Settings registrations, in the order the generated hooks object lists them; an "entry" one runs hook-entry.py.
REGISTRATIONS = [
	# The gate steps of the pre entry run in it (ENTRIES["pre"]); its ceiling covers the commit gate and the reviewer's mutants.
	{"event": "PreToolUse", "entry": "pre", "timeout_key": ("commit_gate_seconds", "mutate_request_seconds"), "onFailure": "block"},
	{"event": "UserPromptSubmit", "entry": "prompt"},
	{"event": "SessionStart", "command": REPO_CHECK, "replaces": [old(SETTINGS_SOURCE, "SessionStart", REPO_CHECK)]},
]

REMOVED = {
	inSettings("PreToolUse", "fetch-origin.py", "Skill"): "fetch-origin retired: pr-conflict fetches origin in its own logic (driver/pr_conflict_node.py), run outside the sandbox by hooks/worker/pr_conflict.py (legacy/hooks/worker/)",
	inSettings("UserPromptSubmit", "fetch-origin.py"): "fetch-origin retired: the typed /pr-conflict runs the same check, and its fetch, through hooks/worker/pr_conflict.py (legacy/hooks/worker/)",
	inSettings("SessionStart", "session-mark.py"): "session-mark.py belonged to the retired headless-worker lifecycle; no active reader consumes its session marks",
	inSettings("SessionEnd", "session-mark.py"): "session-mark.py belonged to the retired headless-worker lifecycle; no active reader consumes its session marks",
	inSettings("PreToolUse", "bash-guard.py", "Bash"): "bash_guard retired: the Bash deny of a leading cd is done by the permission settings (denyInsteadOfPrompting), legacy/hooks/guards/",
	inSettings("PostToolUse", "merge-origin.py", "Bash"): "merge-origin retired: the merge is the driver's merge node (driver/merge_origin_node.py); the hook is legacy/hooks/worker/merge_origin.py",
	inSettings("PostToolUse", "flow-next.py", "Agent|SendMessage"): "flow-next.py retired with the scripted flow (legacy/hooks/worker/)",
	inSettings("PostToolUse", "flow-next.py", "Bash", "Bash(git commit *)"): "flow-next.py retired with the scripted flow (legacy/hooks/worker/)",
	**{old(fm(a), "PostToolUse", oldCmd("flow-next.py", "report"), "SubagentHandback"): "flow-next.py retired with the scripted flow (legacy/hooks/worker/)" for a in LEGACY_REPORT_ROLES},
	inSettings("Stop", "worker-stop.py"): "worker-stop.py retired with the headless-worker chain (legacy/hooks/worker/)",
	inSettings("PreToolUse", "agent-guard.py"): "agent_guard's dispatch and handback checks retired with the worker chain; agent_guard.py retired with crap-gate.py (legacy/hooks/guards/)",
	inSettings("PreToolUse", "block-write-outside-project.py", "Write|Edit|NotebookEdit"):
		"write_scope was replaced by permissions.blockWritesOutsideWorkingDirectories in settings.json",
	inSettings("PreToolUse", "worker-budget.py"): "worker_budget retired with the old worker budget hooks (legacy/hooks/budget/)",
	inSettings("PreToolUse", "worker-progress.py"): "worker-progress retired with the old worker pane reporting (legacy/hooks/budget/)",
	inSettings("PreToolUse", "subagent-budget.py"): "subagent_budget retired (legacy/hooks/budget/): manual dispatches are not budgeted",
	inSettings("PreToolUse", "plan-guard.py", "|".join(PLAN_TOOLS)): "plan_guard retired (legacy/hooks/guards/)",
	old(fm("code-reviewer"), "PreToolUse", oldCmd("mutation.py", "start"), "*"): "the mutation role-end scan retired (gates/mutation_scan.py keeps mutate-request)",
	inSettings("PreToolUse", "dispatch-guard.py", "|".join(DISPATCH)): "dispatch_guard retired (legacy/hooks/guards/)",
	**{old(fm(a), "PreToolUse", oldCmd("report-check.py"), "SubagentHandback"): "report_check retired (legacy/hooks/guards/)" for a in LEGACY_REPORT_ROLES},
	old(fm("developer"), "PreToolUse", oldCmd("crap-gate.py"), "SubagentHandback"): "the developer's role-end crap gate retired (the commit gate is gates/static_gate.py, coverage_gate.py and crap_gate.py)",
	old(fm("code-reviewer"), "PreToolUse", oldCmd("mutation.py"), "SubagentHandback"): "the reviewer's role-end mutation gate retired (gates/mutation_scan.py keeps mutate-request)",
	inSettings("SubagentStart", "subagent-budget.py"): "subagent_budget retired (legacy/hooks/budget/)",
	inSettings("SubagentStart", "agent-guard.py"): "agent_guard's start record retired with the worker chain",
	inSettings("SubagentStart", "subagent-cost.py"): "subagent-cost retired (legacy/hooks/budget/)",
	inSettings("SubagentStop", "agent-guard.py"): "agent_guard's stop record retired with the worker chain",
	inSettings("SubagentStop", "subagent-cost.py"): "subagent-cost retired (legacy/hooks/budget/)",
	inSettings("SubagentStop", "subagent-budget.py"): "subagent_budget retired (legacy/hooks/budget/)",
	old(fm("developer"), "Stop", oldCmd("crap-gate.py")): "the developer's role-end crap gate retired (the commit gate is gates/static_gate.py, coverage_gate.py and crap_gate.py)",
	old(fm("code-reviewer"), "Stop", oldCmd("mutation.py")): "the reviewer's role-end mutation gate retired (gates/mutation_scan.py keeps mutate-request)",
	inSettings("UserPromptSubmit", "agent-guard.py"): "agent_guard's prompt hook retired with the worker chain",
	old(fm("code-reviewer"), "PostToolUse", oldCmd("agent-guard.py"), "SubagentHandback"): "agent_guard's handback record retired with the worker chain",
}


def matcherOf(registration):
	entry = ENTRIES.get(registration.get("entry"), {})
	return registration.get("matcher") or entry.get("matcher")


def commandOf(registration):
	if "entry" in registration:
		return cmd(ENTRY_PROGRAM, registration["entry"])
	return registration["command"]


def timeoutOf(registration, timeouts):
	"""The least seconds the registration's `timeout` may have (the largest of its keys' ceilings), or None for
	the event's default (hooks docs, Common fields: 600, lowered to 30 on UserPromptSubmit)."""
	keys = registration.get("timeout_key")
	if keys is None:
		return None
	keys = (keys,) if isinstance(keys, str) else keys
	return max(int(timeouts[k]) for k in keys)


def settingsHooks(timeouts):
	"""The `hooks` object settings.json must hold for REGISTRATIONS, each timeout the registration's ceiling
	(timeouts = registry rules hook_ceilings_seconds; the installed one may be larger)."""
	out = {}
	for registration in REGISTRATIONS:
		hook = {"type": "command"}
		if registration.get("if"):
			hook["if"] = registration["if"]
		hook["command"] = commandOf(registration)
		timeout = timeoutOf(registration, timeouts)
		if timeout is not None:
			hook["timeout"] = timeout
		if registration.get("async"):
			hook["async"] = True
		if registration.get("onFailure"):
			hook["onFailure"] = registration["onFailure"]
		groups = out.setdefault(registration["event"], [])
		matcher = matcherOf(registration)
		group = next((g for g in groups if g.get("matcher") == matcher), None)
		if group is None:
			group = {"matcher": matcher, "hooks": []} if matcher else {"hooks": []}
			groups.append(group)
		group["hooks"].append(hook)
	return {event: out[event] for event in EVENT_ORDER if event in out}


def oldIds(snapshot):
	"""Every registration of the old snapshot (settings and agent frontmatter), as ids (old())."""
	ids = []
	for event, groups in snapshot["settings"].items():
		for group in groups:
			for hook in group["hooks"]:
				ids.append(old(SETTINGS_SOURCE, event, hook["command"], group.get("matcher"), hook.get("if")))
	for agent, events in snapshot["frontmatter"].items():
		for event, groups in events.items():
			for group in groups:
				for hook in group["hooks"]:
					ids.append(old(fm(agent), event, hook["command"], group.get("matcher"), hook.get("if")))
	return ids


def replacedIds():
	ids = [i for entry in ENTRIES.values() for s in entry["steps"] for i in s["replaces"]]
	return ids + [i for registration in REGISTRATIONS for i in registration.get("replaces", [])]


def tableAgents():
	"""Every agent name a step filters on."""
	return sorted({a for entry in ENTRIES.values() for s in entry["steps"] for a in (s["agents"] or ())})


def knownAgents(projectDir, builtin):
	"""Agent types the hooks know: agents/<name>.md of this home and of the project's .claude/agents/, and the
	built-in ones (rules builtin_agent_types)."""
	names = set(builtin)
	directories = [os.path.join(HOME_ROOT, "agents")] + (
		[os.path.join(projectDir, ".claude", "agents")] if projectDir else []
	)
	for directory in directories:
		try:
			names |= {n[:-3] for n in os.listdir(directory) if n.endswith(".md")}
		except OSError:
			pass
	return names


def applies(s, data):
	"""Whether step s runs for this hook input (its tools, agents and prompt filters)."""
	if s["tools"] is not None and data.get("tool_name") not in s["tools"]:
		return False
	if s["agents"] is not None and data.get("agent_type") not in s["agents"]:
		return False
	return s["prompt"] is None or re.match(s["prompt"], data.get("prompt") or "") is not None
