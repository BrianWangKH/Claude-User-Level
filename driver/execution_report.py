"""Read-only execution history for CLI and UI clients. Run from the installed root with python3 -m driver.execution_report."""

import argparse
import json
import sys
import time
from pathlib import Path

from driver import config, execution_metrics, run_cost, run_status


VERSION = 1


def historyPath(root, run):
	return Path(root) / f"{run_status.validateRunId(run)}.history.jsonl"


def record(root, document, progressPath, timestamp=None, taskId=None, *, payload=None):
	"""Append only selected facts. Never retain checkpoint values, messages, tool arguments or session IDs."""
	run = document["thread"]
	event = document["event"]
	row = {key: document[key] for key in ("topic", "node", "next", "rounds", "judge_calls", "outcome", "event")}
	row.update(task_id=taskId, version=VERSION, run_id=run, thread_id=run, parent_run_id=document.get("parent_run_id"),
		ts=time.time() if timestamp is None else timestamp)
	row.update(execution_metrics.facts(row, payload or {}))
	if document.get("child_run"):
		row["child_run"] = document["child_run"]
	if progressPath and event in ("end", "interrupt", "error"):
		records = run_cost.readProgress(progressPath)
		summary = run_cost.collect(records, run)
		if summary["sessions"]:
			row["usage"] = {key: summary[key] for key in ("roles", "total")}
			row["attempts"] = run_cost.attempts(records, run)
	line = (json.dumps(row, allow_nan=False) + "\n").encode()
	with historyPath(root, run).open("a+b") as handle:
		trimPartialLine(handle)
		handle.write(line)


def trimPartialLine(handle):
	"""The run lock serializes writers. Only newline-terminated records are committed."""
	size = handle.seek(0, 2)
	if not size:
		return
	handle.seek(-1, 2)
	if handle.read(1) == b"\n":
		return
	while size:
		offset = max(0, size - 8192)
		handle.seek(offset)
		index = handle.read(size - offset).rfind(b"\n")
		if index >= 0:
			handle.truncate(offset + index + 1)
			return
		size = offset
	handle.truncate(0)


def durations(events):
	"""Pair completed visits inside one invocation. Parent timings include their children."""
	starts, nodes = {}, {}
	start = config.driverValue("driver_progress_node_start_event")
	end = config.driverValue("driver_progress_node_end_event")
	for row in events:
		node = row["node"]
		key = (node, row.get("task_id"))
		if row["event"] == "start":
			starts.clear()
		elif row["event"] == start:
			starts[key] = row["ts"]
			nodes.setdefault(node, {"visits": 0, "completed_pairs": 0, "seconds": 0.0})["visits"] += 1
		elif row["event"] == end and key in starts:
			started = starts.pop(key)
			elapsed = row["ts"] - started
			if elapsed >= 0:
				nodes[node]["seconds"] += elapsed
				nodes[node]["completed_pairs"] += 1
	return nodes


class Reports:
	"""Read history without importing the graph runtime or opening the checkpoint database."""

	def __init__(self, root=None):
		self.root = Path(root or config.driverValue("driver_state_dir")).expanduser()

	def get_events(self, run):
		rows = []
		with historyPath(self.root, run).open("rb") as handle:
			for line in handle:
				if not line.endswith(b"\n"):
					break
				row = json.loads(line)
				if not isinstance(row, dict) or row.get("version") != VERSION or row.get("run_id") != run:
					raise ValueError("incompatible execution history")
				if not isinstance(row.get("ts"), (float, int)):
					raise ValueError("invalid event timestamp")
				rows.append(row)
		if not rows:
			raise ValueError("no complete execution events")
		return rows

	def get_run(self, run):
		rows = self.get_events(run)
		last = rows[-1]
		result = {key: last[key] for key in ("version", "run_id", "thread_id", "parent_run_id", "event",
			"node", "next", "outcome")}
		result["waiting_for"] = [n for n in last["next"] if n in run_status.WAITING_NODES] if last["event"] in ("end", "interrupt") else []
		result["topic"] = next((r["topic"] for r in reversed(rows) if r["topic"]), "")
		result["started_at"] = rows[0]["ts"]
		result["updated_at"] = last["ts"]
		result["metrics"] = metrics(rows)
		result["graph"] = graph(rows)
		children = list(dict.fromkeys(row["child_run"] for row in rows if row.get("child_run")))
		if children:
			result["child_runs"] = children
			usage, tasks = self.combinedUsage(run, children, result["metrics"]["usage"])
			result.update(combined_usage=usage, tasks=tasks)
			result["priced_usd_per_completed_task"] = execution_metrics.unitCost(result)
		return result

	def combinedUsage(self, run, children, own):
		total = run_cost.emptyTotal()
		missing = []
		tasks = []
		for key in [run, *children]:
			usage = own
			if key != run:
				try:
					rows = self.get_events(key)
					child = metrics(rows) if rows[-1].get("parent_run_id") == run else {}
				except (ValueError, OSError, KeyError, TypeError):
					child = {}
				tasks.append(child.get("advanced"))
				usage = child.get("usage")
			if not usage:
				missing.append(key)
				continue
			for field in total:
				if field == "tokens":
					run_cost.addTokens(total[field], usage["total"][field])
				else:
					total[field] += usage["total"][field]
		return {"known_total": total if total["sessions"] else None, "missing_runs": missing}, execution_metrics.taskSummary(tasks)

	def list_runs(self):
		items = []
		for path in self.root.glob("*.history.jsonl"):
			try:
				report = self.get_run(path.name.removesuffix(".history.jsonl"))
			except (OSError, ValueError, KeyError, TypeError) as error:
				print(f"warning: skipping {path.name}: {error}", file=sys.stderr)
				continue
			items.append({k: v for k, v in report.items() if k not in ("metrics", "graph")})
		return sorted(items, key=lambda item: item["updated_at"], reverse=True)

	def get_metrics(self, run):
		return metrics(self.get_events(run))

	def get_graph(self, run):
		return graph(self.get_events(run))

	def compare_runs(self, runs):
		return [self.get_run(run) for run in runs]


def metrics(rows):
	last = rows[-1]
	snapshot = next((row for row in reversed(rows) if "usage" in row), {})
	calls = last["judge_calls"]
	if "attempts" in snapshot:
		observed = sum(item.get("role") == "flow-judge" for item in snapshot["attempts"])
		calls = observed if snapshot is last else max(calls, observed)
	return {**execution_metrics.summarize(rows, snapshot), "rounds": last["rounds"], "judge_calls": calls, "nodes": durations(rows),
		"usage": snapshot.get("usage"), "usage_as_of": snapshot.get("ts")}


def graph(rows):
	"""Chronological visits, including repeats. Consecutive starts need not be direct graph edges."""
	start = config.driverValue("driver_progress_node_start_event")
	return [r["node"] for r in rows if r["event"] == start]


def render(report):
	lines = [f"{report['run_id']}  {report['topic']}  {report['event']}  {report['outcome'] or '-'}"]
	if report["waiting_for"]:
		lines.append("Waiting for: " + ", ".join(report["waiting_for"]))
	if "fixed_usage" in report:
		fixed = report["fixed_usage"]
		lines.append(f"Fixed usage ({fixed['target']}) USD: {execution_metrics.display(fixed['usd'])}")
		if fixed["missing_runs"]:
			lines.append("Cannot reprice: " + ", ".join(fixed["missing_runs"]))
	if report.get("child_runs"):
		lines.append("Feature runs: " + ", ".join(report["child_runs"]))
		lines.extend(execution_metrics.taskLines(report["tasks"]))
		unit = execution_metrics.display(report["priced_usd_per_completed_task"])
		lines.append(f"Priced USD per completed task: {unit}")
		combined = report["combined_usage"]
		if combined["known_total"]:
			lines.append(f"Combined priced USD {combined['known_total']['usd']:.4f}")
		if combined["missing_runs"]:
			lines.append("Usage unavailable for: " + ", ".join(combined["missing_runs"]))
	return lines + renderMetrics(report)


def renderMetrics(report):
	lines = []
	if "metrics" not in report:
		return lines
	data = report["metrics"]
	lines.append(f"Failed rounds: {data['rounds']}  Judge calls: {data['judge_calls']}")
	lines.extend(execution_metrics.lines(data))
	for name, node in data["nodes"].items():
		lines.append(f"{name}: {node['completed_pairs']}/{node['visits']} timed, {node['seconds']:.2f}s")
	if not data["usage"]:
		lines.append("Usage unavailable")
	else:
		for role, usage in data["usage"]["roles"].items():
			lines.append(f"{role}: {usage['tokens']}  priced USD {usage['usd']:.4f}  unpriced messages {usage['unpriced_messages']}")
	return lines


def comparePrices(reader, item, target):
	prices = config.priceModels()
	if target not in prices:
		raise ValueError("no configured prices for " + target)
	totals = {}
	missing = []
	for run in [item["run_id"], *item.get("child_runs", [])]:
		try:
			rows = reader.get_events(run)
			valid = run == item["run_id"] or rows[-1].get("parent_run_id") == item["run_id"]
			cost = execution_metrics.reprice(metrics(rows), target, prices) if valid else None
		except (OSError, ValueError, TypeError, KeyError):
			cost = None
		if not cost:
			missing.append(run)
			continue
		for key, value in cost.items():
			totals[key] = totals.get(key, 0) + value
	return {"target": target, "rates_usd_per_million": prices, "usd": totals if not missing else None,
		"missing_runs": missing}


def arguments():
	parser = argparse.ArgumentParser(description="List recorded runs or inspect one or more run IDs.")
	parser.add_argument("runs", nargs="*")
	parser.add_argument("--json", action="store_true")
	parser.add_argument("--events", action="store_true")
	parser.add_argument("--reprice", metavar="MODEL", help="Compare fixed token usage at configured rates")
	args = parser.parse_args()
	if args.reprice and (not args.runs or args.events):
		parser.error("--reprice needs run IDs and cannot be combined with --events")
	return parser, args


def main():
	parser, args = arguments()
	reader = Reports()
	try:
		if args.events:
			if len(args.runs) != 1:
				parser.error("--events requires one run ID")
			print(json.dumps(reader.get_events(args.runs[0])))
			return
		items = reader.compare_runs(args.runs) if args.runs else reader.list_runs()
		if args.reprice:
			for item in items:
				item["fixed_usage"] = comparePrices(reader, item, args.reprice)
		if args.json:
			print(json.dumps(items))
		else:
			for item in items:
				print("\n".join(render(item)))
	except (OSError, ValueError) as error:
		parser.error(str(error))


if __name__ == "__main__":
	main()
