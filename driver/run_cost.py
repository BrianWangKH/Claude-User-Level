"""The cost of one minor-fix run: every claude -p process of every role (resumed ones and retries included), summed.

Source: the worktree's progress file (adapter.progressPathIn, under the common git dir, so it stays after the worktree is
removed). Each role process writes a session_start record first (its resume id), then its usage per message (model and
tokens, once per message id) and tool calls, and its result line last (session_id, total_cost_usd, usage).

How the cost adds up (the evidence is in docs/lessons/cost.md and docs/estimate-calibration.md "USD is
cumulative"): a resumed session's result total_cost_usd and usage are the whole session's running total, not the
process's. So a session (one session_id) counts its LAST result, never the sum of its processes' results. A process
that printed no result (killed, timed out) has no total: its messages are priced from home.json prices.models, a lower
bound; a model with no price is left out and counted as unpriced, never as free. A process after the session's last
result is added from its messages the same way.

The run's record goes to the main checkout (driver_cost_dir_name): history.tsv rows in the old flow's columns (a
finish replaces the rows of its own run, found by the driver-run= note tag, and no other row), and driver-runs/<run>.json
with the tokens by kind. Token kinds that the history's columns do not hold (input, output, cache writes, cache reads)
are kept only in the JSON.
"""

import csv
import datetime
import fcntl
import json
import os
import re
import time

from driver import adapter, config, git

ROLE_EVENTS = ("usage", "tool_call", "result")  # the records of a role process; session_start opens one


def _value(key):
	return config.driverValue(key)


def emptyTokens():
	return {kind: 0 for kind in _value("driver_cost_usage_keys")}


def addTokens(into, more):
	for kind in into:
		into[kind] += more.get(kind, 0)
	return into


def cleanHistoryCell(value):
	"""Keep control characters and spreadsheet formula prefixes inert in the human-readable TSV history."""
	value = str(value).replace("\t", " ").replace("\r", " ").replace("\n", " ")
	if value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
		return "'" + value
	return value


def tokensOf(usage):
	"""The token counts of one CLI usage dict, by token kind (driver_cost_usage_keys); a missing field counts as 0."""
	return {kind: int(usage.get(field) or 0) for kind, field in _value("driver_cost_usage_keys").items()}


def priceUsage(usage, prices):
	"""USD of one usage dict at one model's prices, or None when the model has no price. Cache writes are priced by
	lifetime when the usage splits them (driver_cost_cache_write_split_key), else all at the 5-minute rate."""
	if prices is None:
		return None
	keys = _value("driver_cost_usage_keys")
	tokens = tokensOf(usage)
	split = usage.get(_value("driver_cost_cache_write_split_key"))
	if isinstance(split, dict):
		writes5 = int(split.get("ephemeral_5m_input_tokens") or 0)
		writes1 = int(split.get("ephemeral_1h_input_tokens") or 0)
	else:
		writes5, writes1 = tokens["cache_write"], 0
	return priceTokens(tokens, prices, writes5, writes1)


def priceTokens(tokens, prices, writes5, writes1):
	rates = (
		(tokens["input"], "input_usd_per_mtok"),
		(tokens["output"], "output_usd_per_mtok"),
		(writes5, "cache_write_5m_usd_per_mtok"),
		(writes1, "cache_write_1h_usd_per_mtok"),
		(tokens["cache_read"], "cache_read_usd_per_mtok"),
	)
	return sum(count * prices[rate] for count, rate in rates) / 1000000


def readProgress(path):
	"""The records of a progress file in order; a line that is not a JSON object is skipped. [] when there is no file."""
	if not os.path.isfile(path):
		return []
	records = []
	with open(path, encoding="utf-8") as handle:
		for line in handle:
			try:
				record = json.loads(line)
			except ValueError:
				continue
			if isinstance(record, dict):
				records.append(record)
	return records


def emptyTotal():
	return {"sessions": 0, "tokens": emptyTokens(), "usd": 0.0, "minutes": 0.0, "unpriced_messages": 0}


def _numbers(records):
	return [r["ts"] for r in records if isinstance(r.get("ts"), (int, float))]


def _segments(records, run):
	"""The role processes of the run, in order: {role, resume, started, records}. The run's window starts at its first
	graph record; a process before it (an earlier run of the same worktree) is not the run's."""
	graphRole = _value("driver_progress_graph_role")
	starts = [r["ts"] for r in records if r.get("run") == run and isinstance(r.get("ts"), (int, float))]
	if not starts:
		return []
	since = min(starts)
	sessionStart = _value("driver_progress_session_start_event")
	segments = []
	for record in records:
		ts = record.get("ts")
		if record.get("role") == graphRole or not isinstance(ts, (int, float)) or ts < since:
			continue
		if record.get("event") == sessionStart:
			segments.append({"role": record.get("role", ""), "resume": record.get("resume") or "", "started": ts,
				"runtime": record.get("runtime"), "effort": record.get("effort"), "repair_override": record.get("repair_override"),
				"records": []})
		elif record.get("event") in ROLE_EVENTS and segments:
			segments[-1]["records"].append(record)
	return segments


def _sessionKey(index, segment):
	results = [r for r in segment["records"] if r.get("event") == "result"]
	sessionId = results[-1].get("session_id") if results else None
	if isinstance(sessionId, str) and sessionId:
		return sessionId
	return segment["resume"] or ("unnamed", index)  # a process with no id: its own session


def _sessionOf(key, members):
	"""One session (its processes, in order) as a dict: the last result's cumulative total and usage, plus the messages of the
	processes after that result priced from their usage; with no result, every message priced."""
	prices = config.priceModels()
	resultAt = None
	for position, (_, segment) in enumerate(members):
		if any(r.get("event") == "result" for r in segment["records"]):
			resultAt = position
	usd, tokens, unpriced, method = 0.0, emptyTokens(), 0, "priced-from-messages"
	later = members if resultAt is None else members[resultAt + 1:]
	if resultAt is not None:
		_, segment = members[resultAt]
		result = [r for r in segment["records"] if r.get("event") == "result"][-1]
		usd = float(result.get("total_cost_usd") or 0)
		tokens = tokensOf(result.get("usage") if isinstance(result.get("usage"), dict) else {})
		method = "cli-total"
	seen = set()
	for _, segment in later:
		for record in segment["records"]:
			if record.get("event") != "usage" or record.get("message_id") in seen:
				continue
			seen.add(record.get("message_id"))
			usage = record.get("usage") if isinstance(record.get("usage"), dict) else {}
			cost = priceUsage(usage, prices.get(record.get("model")))
			addTokens(tokens, tokensOf(usage))
			if cost is None:
				unpriced += 1
			else:
				usd += cost
				if method == "cli-total":
					method = "cli-total + priced-from-messages"
	allRecords = [r for _, segment in members for r in segment["records"]]
	last = max(_numbers(allRecords), default=members[0][1]["started"])
	first = members[0][1]["started"]
	return {"session_id": key if isinstance(key, str) else "",
		"role": members[0][1]["role"], "attempts": len(members),
		"resumed": any(segment["resume"] for _, segment in members),
		"result": resultAt is not None, "method": method, "minutes": (last - first) / 60,
		"tokens": tokens, "usd": usd, "unpriced_messages": unpriced}


def collect(records, run):
	"""The run's sessions and totals from the progress records: {sessions, roles, total}. Sessions in order of their first
	process; roles keyed by role name. A run with no graph record yet has no sessions."""
	segments = _segments(records, run)
	groups, order = {}, []
	for index, segment in enumerate(segments):
		key = _sessionKey(index, segment)
		if key not in groups:
			groups[key] = []
			order.append(key)
		groups[key].append((index, segment))
	sessions = [_sessionOf(key, groups[key]) for key in order]
	roles = {}
	total = emptyTotal()
	for session in sessions:
		role = roles.setdefault(session["role"], emptyTotal())
		for bucket in (role, total):
			bucket["sessions"] += 1
			addTokens(bucket["tokens"], session["tokens"])
			bucket["usd"] += session["usd"]
			bucket["minutes"] += session["minutes"]
			bucket["unpriced_messages"] += session["unpriced_messages"]
	return {"sessions": sessions, "roles": roles, "total": total}


def _runTag(run):
	return f"{_value('driver_cost_run_note_key')}={run}"


def _notesOf(run, session):
	parts = [_runTag(run), f"session={session['session_id'] or 'none'}", f"attempts={session['attempts']}",
		"resumed" if session["resumed"] else "fresh", session["method"]]
	if not session["result"]:
		parts.append(_value("driver_cost_no_result_note"))
	if session["unpriced_messages"]:
		parts.append(f"{_value('driver_cost_unpriced_note')} ({session['unpriced_messages']} messages)")
	return "; ".join(parts)


def renderRows(summary, run, topic, branch, date):
	"""The history rows of one run in the history's columns: one row per session (agent = its role, round = its number in
	the role), then the run's total row (agent driver_cost_branch_agent). Estimate columns are empty: the driver has none."""
	columns = _value("driver_cost_columns")
	rounds = {}
	rows = []

	def row(agent, roundText, usd, minutes, tokens, note):
		values = {"date": date, "topic": topic, "branch": branch, "class": _value("driver_cost_class"), "agent": agent,
			"round": roundText, "actTok": str(sum(tokens.values())), "actMin": f"{minutes:.1f}", "actUsd": f"{usd:.2f}",
			"note": note}
		return [cleanHistoryCell(values.get(column, "")) for column in columns]

	for session in summary["sessions"]:
		role = session["role"]
		rounds[role] = rounds.get(role, 0) + 1
		rows.append(row(role, str(rounds[role]), session["usd"], session["minutes"], session["tokens"],
			_notesOf(run, session)))
	total = summary["total"]
	note = f"{_runTag(run)}; {total['sessions']} sessions"
	if total["unpriced_messages"]:
		note += f"; {_value('driver_cost_unpriced_note')} ({total['unpriced_messages']} messages)"
	rows.append(row(_value("driver_cost_branch_agent"), _value("driver_cost_branch_round"), total["usd"], total["minutes"],
		total["tokens"], note))
	return rows


class _HistoryLock:
	"""history.tsv.lock held (flock) while the history is rewritten: cost-history.py's add and import take the same lock."""

	def __init__(self, path):
		self.path = path + ".lock"

	def __enter__(self):
		os.makedirs(os.path.dirname(self.path), exist_ok=True)
		# nosemgrep: open-never-closed — the context manager stores this lock handle and closes it in __exit__.
		self.handle = open(self.path, "a", encoding="utf-8")
		fcntl.flock(self.handle, fcntl.LOCK_EX)
		return self

	def __exit__(self, *exc):
		fcntl.flock(self.handle, fcntl.LOCK_UN)
		self.handle.close()


def _writeAtomically(path, write):
	"""write(handle) fills a file beside path, which then replaces it: a crash leaves the old file or the new one."""
	os.makedirs(os.path.dirname(path), exist_ok=True)
	temporary = f"{path}.{os.getpid()}.tmp"
	with open(temporary, "w", encoding="utf-8", newline="") as handle:
		write(handle)
		handle.flush()
		os.fsync(handle.fileno())
	os.replace(temporary, path)


def _isTagged(line, tag):
	return bool(line) and tag in (line[-1] or "").split("; ")


def writeRun(mainDir, run, topic, branch, date, summary, rows):
	"""Writes the run's detail JSON, then replaces the run's rows in history.tsv (other rows are copied as they are). Returns
	the detail file's path. Raises on a write failure: the caller reports it, and nothing else is changed by it."""
	costDir = os.path.join(mainDir, _value("driver_cost_dir_name"))
	detailPath = os.path.join(costDir, _value("driver_cost_runs_dir_name"), f"{run}.json")
	detail = {"run": run, "topic": topic, "branch": branch, "date": date, "sessions": summary["sessions"],
		"roles": summary["roles"], "total": summary["total"]}
	_writeAtomically(detailPath, lambda handle: json.dump(detail, handle, indent=1, sort_keys=True))
	historyPath = os.path.join(costDir, _value("driver_cost_history_file_name"))
	tag = _runTag(run)
	with _HistoryLock(historyPath):
		header, body = _readRaw(historyPath, _value("driver_cost_columns"))
		kept = [line for line in body if not _isTagged(line, tag)]

		def write(handle):
			# nosemgrep: use-defusedcsv — every cell, including preserved rows, is formula-escaped before writing.
			writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
			writer.writerow(header)
			writer.writerows([[cleanHistoryCell(cell) for cell in row] for row in kept])
			writer.writerows([[cleanHistoryCell(cell) for cell in row] for row in rows])

		_writeAtomically(historyPath, write)
	return detailPath


def _readRaw(path, columns):
	"""(header, body rows) of a history file as the raw cells, so no other row changes; a missing file has the driver's header."""
	if not os.path.isfile(path):
		return columns, []
	with open(path, encoding="utf-8", newline="") as handle:
		lines = list(csv.reader(handle, delimiter="\t"))
	if not lines:
		return columns, []
	return lines[0], lines[1:]


def recordRun(state, now=time.time):
	"""The node's record of the whole run: reads the progress file of the run's worktree and writes the record into the main
	checkout (state main_dir). Returns the run's total (a dict with usd, tokens, sessions ...). Any failure raises: the finish
	node reports it and keeps its own result."""
	mainDir, cwd, run = state["main_dir"], state["cwd"], state["run"]
	topic = state.get("topic") or state.get("branch") or ""
	branch = state.get("branch") or ""
	_, commonDir = git.gitDirs(mainDir)
	records = readProgress(adapter.progressPathIn(commonDir, cwd))
	summary = collect(records, run)
	date = datetime.datetime.fromtimestamp(now()).date().isoformat()
	rows = renderRows(summary, run, topic, branch, date)
	writeRun(mainDir, run, topic, branch, date, summary, rows)
	return summary["total"]


def modelId(value):
	"""A model label, never a URL, absolute path or free-form diagnostic."""
	if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:+-]*(?:/[A-Za-z0-9][A-Za-z0-9._:+-]*)?", value):
		return value
	return "unknown"


def observedTokens(index, segment, seen):
	models = {}
	key = _sessionKey(index, segment)
	for record in segment["records"]:
		message = (key, record.get("message_id"))
		if record["event"] != "usage" or message in seen:
			continue
		seen.add(message)
		model = modelId(record.get("model"))
		usage = record.get("usage") or {}
		counts = models.setdefault(model, {**emptyTokens(), "writes_1h": 0, "writes_unknown": 0})
		tokens = tokensOf(usage)
		addTokens(counts, tokens)
		split = usage.get(_value("driver_cost_cache_write_split_key")) or {}
		writes = int(split.get("ephemeral_1h_input_tokens") or 0)
		counts["writes_1h"] += writes
		counts["writes_unknown"] += abs(tokens["cache_write"] - writes - int(split.get("ephemeral_5m_input_tokens") or 0))
	return models


def attempts(records, run):
	"""Process metadata and observed message usage. Keep cumulative session totals separate."""
	rows = []
	seen = set()
	for index, segment in enumerate(_segments(records, run)):
		models = observedTokens(index, segment, seen)
		rows.append(attemptDetails(segment, models))
	return rows


def hasUsage(segment, models):
	results = [r for r in segment["records"] if r["event"] == "result"]
	if results:
		return isinstance(results[-1].get("total_cost_usd"), (int, float))
	return bool(models)


def attemptDetails(segment, models):
	effort = segment["effort"]
	runtime = segment["runtime"]
	override = segment["repair_override"]
	return {"role": segment["role"], "resumed": bool(segment["resume"]), "models": models,
		"usage_observed": hasUsage(segment, models),
		"runtime": runtime if runtime in ("claude", "opencode") else None,
		"effort": effort if effort in ("none", "low", "medium", "high", "xhigh", "max") else None,
		"repair_override": override if isinstance(override, bool) else None}
