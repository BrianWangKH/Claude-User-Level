"""Foreground Epic commands. The owner checks out epic/<topic> and supplies plans/topics/<topic>.md."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import sys

from driver import adapter, config, decisions, git, minor_fix_run as life, plan_branch, run_control, run_status

VERSION = "epic-v1"


def request(main, topic):
	from driver import epic_tasks

	path = Path(plan_branch.planFileOf(main, topic))
	if not path.is_file() or path.resolve() != path:
		raise life.Refused(f"missing or redirected Epic request: {path}")
	state = {"run": life.checkRun(f"epic-{topic}-{secrets.token_hex(8)}"), "cwd": main, "topic": topic,
		"target": f"epic/{topic}", "plan": str(path.relative_to(main)),
		"plan_fingerprint": hashlib.sha256(path.read_bytes()).hexdigest()}
	epic_tasks.start(state)
	return state


def compileEpic(saver, run, main, budgets):
	from driver import epic_tasks

	return epic_tasks.buildEpicFlow(life.runnerFor(), life.runEvidence(run), saver, budgets=budgets,
		crapJudge=life.crapJudgeFor(main), trackChildren=True, **life.lifeRunnersFor(main))


def prepare(saver, main, common, topic):
	marker = "epic." + topic
	previous = life.readNonce(common, marker)
	if previous:
		cfg = life.threadOf(life.checkRun(previous))
		checkpoint = saver.get(cfg)
		if checkpoint and checkpoint["channel_values"].get("outcome") != "accepted":
			raise life.Refused(f"unfinished Epic {previous}: use status, answer, resume or abandon")
	state = request(main, topic)
	run = state["run"]
	directory = Path(life.runDirOf(run))
	conversation = life.budgetsOf(main, topic)
	directory.mkdir(parents=True)
	(directory / config.driverValue("driver_graph_kind_file_name")).write_text(VERSION + "\n", encoding="utf-8")
	budgets = life.writeBudgetSnapshot(directory, conversation)
	state["role_budgets"] = budgets
	graph = compileEpic(saver, run, main, budgets)
	life.writeNonce(common, marker, run)
	return graph, run, state


def controlFor(run, main):
	directory = life.runDirOf(run)
	control = run_control.readJson(run_control.controlPath(directory))
	if life.graphVersion(directory) != VERSION or not control or control.get("worktree") != main or control.get("run") != run:
		raise life.Refused(f"no matching Epic run in this checkout: {run}")
	return control


def activeControl(run, main, common):
	control = controlFor(run, main)
	if life.readNonce(common, "epic." + life.checkTopic(control["topic"])) != run:
		raise life.Refused("Epic run was abandoned or superseded")
	if life.liveGroups(life.runDirOf(run)):
		raise life.Refused("Epic still has live role processes")
	return control


def abandon(saver, main, common, run):
	"""The caller holds the same checkout lock as start, answer and resume."""
	control = activeControl(run, main, common)
	checkpoint = saver.get(life.threadOf(run))
	if not checkpoint or checkpoint["channel_values"].get("outcome") == "accepted":
		raise life.Refused("no unfinished Epic to abandon")
	document = run_status.snapshotDocument(run, checkpoint["channel_values"], [], None, "end")
	run_status.RunActivity(run, adapter.progressPathIn(common, main)).update(document)
	document.update(outcome="abandoned", message="", topic=control["topic"])
	run_status.writeFile(life.runDirOf(run), document)
	# Only the active pointer grants continuation. Status remains a read-only projection for clients.
	life.removeIfExists(life.markerPath(common, "epic." + control["topic"]))
	life.recordEvent(document, None, None)
	from driver import epic_report
	epic_report.abandonPendingChild(checkpoint["channel_values"], run)
	print("Abandoned", run, "without removing branches, worktrees or checkpoints.")


def continuation(saver, main, common, args):
	from langgraph.types import Command

	run = life.checkRun(args.run)
	control = activeControl(run, main, common)
	budgets = life.runBudgets(run, main, control["topic"])
	graph = compileEpic(saver, run, main, budgets)
	snapshot = graph.get_state(life.threadOf(run))
	values = snapshot.values
	if not snapshot.next or values.get("cwd") != main or values.get("run") != run or values.get("topic") != control["topic"]:
		raise life.Refused("no matching unfinished Epic checkpoint")
	life.verifyRunBudgets(run, budgets, values)
	if bool(snapshot.interrupts) != (args.command == "answer"):
		raise life.Refused("use answer for a pending decision and resume for an interrupted process")
	if snapshot.interrupts:  # a stop without recorded choices is judged inside the graph, which then asks again
		refused = decisions.refusalOf(args.decision, snapshot.interrupts[0].value.get("choices", ()))
		if refused:
			raise life.Refused(refused)
	return graph, run, Command(resume=args.decision) if snapshot.interrupts else None


def execute(args, main, common):
	from driver import store

	with life.runLock(common, main), store.openCheckpointer(life.databasePath()) as saver:
		if args.command == "abandon":
			return abandon(saver, main, common, life.checkRun(args.run))
		if args.command == "start":
			graph, run, data = prepare(saver, main, common, life.checkTopic(args.topic))
			topic = args.topic
		else:
			graph, run, data = continuation(saver, main, common, args)
			topic = controlFor(run, main)["topic"]
		run_control.recordRunStart(life.runDirOf(run), run, topic, main, life.logPathOf(run))
		print(run, flush=True)
		cfg = life.threadOf(run)
		with life.recordingGroups(run):
			life.runTracked(graph, data, cfg, common, main, run)
		snapshot = graph.get_state(cfg)
		if snapshot.interrupts:
			request = snapshot.interrupts[0].value
			print("\n".join([request["message"], *request.get("answers", [])]))
		elif snapshot.values.get("outcome") == "accepted":
			print("Accepted", snapshot.values["target"], snapshot.values["tip"])
		else:
			raise life.Refused("Epic stopped without approval or a decision")


def parser():
	command = argparse.ArgumentParser(description=__doc__)
	command.add_argument("--main", default=".", help="Main checkout on epic/<topic>")
	verbs = command.add_subparsers(dest="command", required=True)
	verbs.add_parser("start").add_argument("topic")
	for name in ("resume", "status", "answer", "abandon"):
		item = verbs.add_parser(name)
		item.add_argument("run")
		if name == "answer":
			item.add_argument("decision")
	return command


def main(argv=None):
	args = parser().parse_args(argv)
	for name in config.driverValue("driver_child_env_drop_names"):
		os.environ.pop(name, None)
	try:
		root = os.path.realpath(args.main)
		common = life.requireMainCheckout(root)
		if git.git(root, "rev-parse", "--show-toplevel").strip() != root:
			raise life.Refused("--main must be the checkout root")
		if args.command == "status":
			control = controlFor(life.checkRun(args.run), root)
			print(json.dumps({**life.readStatusOf(args.run), "running": run_control.isRunning(control)}))
		else:
			with life.interruptOnTerm():
				execute(args, root, common)
	except (life.Refused, ValueError) as error:
		print(f"refused: {error}", file=sys.stderr)
		return life.exitCode("refused")
	except life.ERRORS as error:
		print(f"error: {error}", file=sys.stderr)
		return life.exitCode("error")
	return life.exitCode("done")


if __name__ == "__main__":
	sys.exit(main())
