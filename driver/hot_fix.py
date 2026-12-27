"""One worker owns diagnosis, regression tests and implementation. The parent owns review and landing."""

from driver import commit_node, config, implementation, minor_fix, nodes, role_guard
from driver.budgets import roleBudgets

WORKER = role_guard.HOT_FIX


def buildHotFix(*args, **kwargs):
	return minor_fix.buildTopicGraph(*args, hot=True, **kwargs)


def workerPrompt(state):
	with open(state["protected_plan"], encoding="utf-8") as handle:
		request = handle.read()
	return f"Hot fix request:\n{request}\n{minor_fix.developerPromptOf(state, WORKER)}"


def workerNode(adapter, evidenceDir, budget):
	role = nodes.roleNode(WORKER, adapter, evidenceDir, budget, workerPrompt)
	return minor_fix.consumesDecision(role)


def workerGuard(state):
	update = nodes.roleCompareNode(WORKER)(state)
	if update["role_guard_outcome"] not in minor_fix.GUARD_PASSED:
		return {**update, **implementation.stop("worker_guard", update["message"], update)}
	report = state.get("report") or {}
	if report.get("STATUS") != minor_fix.STATUS_DONE:
		reason = report.get("BODY") or state.get("message") or "worker did not finish"
		return implementation.stop("worker_snapshot", reason, report)
	return {**update, "next_step": "worker_gates"}


def repair(state, gate, scope):
	return implementation.retry(state, scope, gate["message"], gate, step="worker_snapshot")


def combinedCommit(state):
	update = implementation.commitStep(None)(state)
	if update.get("commit_status") == commit_node.NOTHING:
		return {**update, **implementation.stop("worker_snapshot", config.driverValue("driver_commit_nothing_reason"), update)}
	return update


def buildWorker(adapter, evidenceDir, values, baseRef, checks, checkpointer=None):
	"""Keep the entire pending change until the gates pass, then commit it as one unit."""
	def start(state):
		update = implementation.enter(state, first="worker_snapshot")
		return {**update, "scope": "hot", "role_budgets": roleBudgets(state.get("role_budgets", values))}

	def work(state):
		run = workerNode(adapter, evidenceDir, state["role_budgets"][WORKER])
		return {**run(state), "next_step": "worker_guard"}

	def gates(state):
		return implementation.runChecks(state, checks, implementation.TopicSource(baseRef), "hot", "commit_impl", repair)

	steps = {"enter": start, "worker_snapshot": implementation.snapshotStep("worker"), "worker": work,
		"worker_guard": workerGuard, "worker_gates": gates, "commit_impl": combinedCommit}
	return implementation.compileSteps(steps, checkpointer)


def conflictQa(worker):
	"""Adapt the shared conflict graph's test repair slot to the same worker."""
	def run(state):
		update = worker(state)
		done = update.get("report", {}).get("STATUS") == minor_fix.STATUS_DONE
		return {**update, "qa_outcome": minor_fix.QA_DONE if done else "blocked"}
	return run
