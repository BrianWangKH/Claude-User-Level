"""Record a nested Feature under its own run ID while the Epic owns the checkpoint."""

import sys

from driver import adapter, execution_report, minor_fix_run as life, run_status


def runFeature(graph, data, parent):
	run = data["run"]
	common = life.requireMainCheckout(data["main_dir"])
	worktree = life.worktreePathOf(data["main_dir"], data["topic"])
	path = adapter.progressPathIn(common, worktree)
	sink = life.progressSink(common, worktree)

	current = dict(data)
	calls = run_status.RunActivity(run, path)

	def note(node, event, task=None):
		waiting = ["needs_decision"] if current.get("waiting_for_decision") else []
		doc = run_status.snapshotDocument(run, current, waiting, node, event)
		calls.update(doc)
		doc["parent_run_id"] = parent
		life.recordEvent(doc, path, task)

	with life.runLock(common, worktree):
		return life.runGraph(graph, data, None, sink, run, note, nestedState=current)


def abandonPendingChild(values, parent):
	child = values.get("child_run")
	if not child:
		return
	try:
		last = execution_report.Reports(life.stateDir()).get_events(child)[-1]
		if last.get("parent_run_id") == parent and last["event"] != "end":
			doc = dict(last, thread=child, event="end", outcome="abandoned", node=None, next=[])
			life.recordEvent(doc, None, None)
	except (OSError, ValueError, KeyError, TypeError) as error:
		print(f"warning: cannot close Feature history: {error}", file=sys.stderr)
