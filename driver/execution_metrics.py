"""Allowlisted task evidence and offline aggregates. No graph or checkpoint dependencies."""

from collections import Counter
import hashlib
import json
import re

from driver import config, run_cost, verification_modes

CHECKS = frozenset(config.driverValue("driver_gate_kinds"))
REVIEWS = {"code_reviewer": "review_outcome", "spec_review": "spec_review_outcome",
	"verify": "verify_outcome", "verifier": "verifier_outcome", "acceptance": "outcome", "epic_review": "outcome"}
VERDICTS = {"approved": "pass", "awaiting-approval": "pass", "fail": "block", "findings": "block",
	"revise": "block", "questions": "questions", "needs-decision": "needs-decision", "limit": "limit"}
OLDER = "older_build_sources"
JUDGMENTS = {"clear", "ask-user", "must-fix", "todo-only", "error", "limit", "deferred"}


def check(name, status, seconds=None, gate=None):
	"""gate: the gate's own result, for the sources its tests' built programs are older than (given_programs.py)."""
	status = VERDICTS.get(status, status if status in ("pass", "block", "skipped", "error", "deferred") else "unknown")
	older = (gate or {}).get(OLDER)
	return {"name": name, "status": status, "seconds": seconds, **({OLDER: older} if older else {})}


def implementationCheck(gate):
	item = check(gate["name"], gate["status"], gate["seconds"], gate)
	if gate["name"] == "red-check" and "cases" in gate:
		item["cases"] = gate["cases"]
	if gate.get("deferred"):
		item["deferred"] = len(gate["deferred"])
	return item


def gateChecks(node, update):
	if node in ("qa_gates", "dev_gates", "worker_gates"):
		return [implementationCheck(g) for g in update.get("check_events", [])
			if g["name"] in CHECKS]
	if node in REVIEWS:
		return [check(node, update.get(REVIEWS[node]))]
	if node == "review_mutant":
		result = update.get("review_mutation", {})
		return [check(node, result.get("status"), gate=result)]
	sources = update.get("branch_results", {}).values()
	if node in ("crap_gate", "merge_crap", "mutation_gate"):
		sources = [update]
	gates = [source.get("gate", {}) for source in sources]
	return [check(g["name"], g.get("status"), gate=g) for g in gates if g.get("name") in CHECKS]


def taskResult(node, payload):
	if payload.get("error") or payload.get("interrupts"):
		return {"stopped": "error" if payload.get("error") else "interrupt"}
	update = payload.get("result")
	if not isinstance(update, dict):
		return {}
	result = {"checks": gateChecks(node, update)}
	result.update(decisions(node, update))
	result.update(revisionFacts(update))
	result.update(environmentFacts(node, update))
	result.update(greenFacts(node, update))
	if node == "mutation_gate" and update.get("mutation_results"):
		items = update["mutation_results"]
		result["mutants"] = mutationCounts(items)
		result["reused_mutants"] = sum(item.get("reused") is True for item in items)
	return result


def environmentFacts(node, update):
	"""The person's approval of environment tests and the outcome of their judged run, per kind: they outlive the record, so
	the report still says which mode each case had and why, and which marked tests were taken out (verification_modes.reportOf)."""
	items = {}
	if node == "needs_decision" and update.get("environment_answered") == "approved":
		items = {kind: verification_modes.reportOf(approval) for kind, approval in update["environment_approval"].items()}
	elif node == "environment_gate":
		items = {kind: keptOf(item) for kind, item in (update.get("environment_result") or {}).items()}
	return {"environment": [{"kind": kind, **item} for kind, item in sorted(items.items())]} if items else {}


def greenFacts(node, update):
	"""The test cases that pass on the base (green_proof.py): the topic's list after a qa round, how each one ended at the reviewer's
	mutants, and what the flow judge answered for one that was not proven."""
	if node == "qa_gates" and update.get("green_cases") is not None:
		return {"green_listed": list(update["green_cases"])}
	if node in ("review_mutant", "judge_route") and (update.get("review_mutation") or {}).get("green") is not None:
		return {"green": [{key: item[key] for key in ("case", "proven", "detail", "judged", "reason") if key in item}
			for item in update["review_mutation"]["green"]]}
	return {}


def greenSummary(rows):
	"""The newest state of each listed case; one no mutants ran for since the list was made has only its id."""
	cases = []
	for row in rows:
		cases = row.get("green", [{"case": case} for case in row["green_listed"]] if "green_listed" in row else cases)
	return cases


def keptOf(result):
	return {key: result[key] for key in ("approved_at", "cases", "removed", "outcome", "head", "seconds") if key in result}


def mutationCounts(items):
	outcomes = ("caught", "survived", "timeout", "invalid")
	return Counter(item["outcome"] if item.get("outcome") in outcomes else "unknown" for item in items)


def revisionFacts(update):
	result = {}
	snapshot = update.get("verified_tree")
	if snapshot:
		data = json.dumps([snapshot["head"], snapshot["files"]], sort_keys=True)
		result["worktree_digest"] = hashlib.sha256(data.encode()).hexdigest()
	for key in ("checked_head", "review_head", "implementation_head", "merge_commit", "tip"):
		if re.fullmatch("[a-f0-9]{40}|[a-f0-9]{64}", str(update.get(key))):
			result[key] = update[key]
	return result


def decisions(node, update):
	result = {}
	judge = update.get("flow_judge_outcome") or update.get("followup_outcome")
	if judge in JUDGMENTS:
		result["judgment"] = judge
	if node == "human_decision" and update.get("outcome") in ("accepted", "retry", "revise"):
		result["human"] = update["outcome"]
	if node in ("count_to_qa", "count_to_qa_only", "count_to_developer"):
		result["repair"] = node.removeprefix("count_to_")
	if node.endswith("_gates") and update.get("next_step") in ("qa_snapshot", "developer_snapshot", "worker_snapshot"):
		result["repair"] = update["next_step"].removesuffix("_snapshot")
	return result


def facts(row, payload):
	event, node = row["event"], row["node"]
	if event == "start":
		invocation = payload.get("invocation", "start")
		return {"metrics_version": 1, "invocation": invocation if invocation in ("start", "answer", "resume") else "unknown"}
	if event == config.driverValue("driver_progress_node_end_event"):
		return taskResult(node, payload)
	return {}


def timing(rows):
	stopped = None
	waiting = 0
	pauses = 0
	for row in rows:
		if row["event"] == "start":
			if stopped is not None:
				waiting += max(0, row["ts"] - stopped)
			stopped = None
		elif row["event"] in ("end", "interrupt") and "needs_decision" in row["next"]:
			stopped = row["ts"]
			pauses += 1
	return {"elapsed_seconds": max(0, rows[-1]["ts"] - rows[0]["ts"]),
		"decision_pauses": pauses, "closed_wait_seconds": waiting}


def checksOf(rows):
	gates = {}
	for row in rows:
		for item in row.get("checks", []):
			gates.setdefault(item["name"], Counter())[item["status"]] += 1
	return gates


def olderBuilds(rows):
	"""{gate: the sources of the home's built programs its tests ran with that the topic had changed}."""
	found = {}
	for item in (item for row in rows for item in row.get("checks", []) if OLDER in item):
		found.setdefault(item["name"], set()).update(item[OLDER])
	return {name: sorted(files) for name, files in found.items()}


def summarize(rows, snapshot):
	if rows[0].get("metrics_version") != 1:
		return {"advanced": None}
	attempts = snapshot.get("attempts", [])
	stats = activity(rows)
	stats.update(mutations=mutationSummary(rows), stopped=Counter(r["stopped"] for r in rows if "stopped" in r))
	stats.update(environment=[item for row in rows for item in row.get("environment", [])], green=greenSummary(rows))
	stats.update(usage_current=snapshot is rows[-1], checks=checksOf(rows), older_builds=olderBuilds(rows), attempts=attempts,
		repair_overrides=overrides(attempts) if snapshot is rows[-1] else None)
	return {"advanced": {**stats, **delivery(rows, stats)}}


def mutationSummary(rows):
	counts = Counter()
	for row in rows:
		counts.update(row.get("mutants", {}))
	decided = counts["caught"] + counts["survived"]
	return {"outcomes": counts, "reused": sum(r.get("reused_mutants", 0) for r in rows), "score": counts["caught"] / decided if decided else None}


def overrides(attempts):
	if not attempts or any(a["repair_override"] is None for a in attempts):
		return None
	return sum(a["repair_override"] is True for a in attempts)


def activity(rows):
	start = config.driverValue("driver_progress_node_start_event")
	visits = Counter(r["node"] for r in rows if r["event"] == start)
	repeated = {role: visits[role] - 1 for role in ("qa", "developer", "worker") if visits[role] > 1}
	fields = {"judge_outcomes": "judgment", "invocations": "invocation", "repairs": "repair", "human_decisions": "human"}
	counts = {label: Counter(r[key] for r in rows if key in r) for label, key in fields.items()}
	return {**timing(rows), **counts, "repeat_visits": repeated}


def display(value):
	return "unavailable" if value is None else str(value)


def lines(data):
	stats = data.get("advanced")
	if not stats:
		return []
	output = [f"Elapsed {stats['elapsed_seconds']:.2f}s, completed decision waits {stats['closed_wait_seconds']:.2f}s",
		f"Invocations {dict(stats['invocations'])}  Judge outcomes {dict(stats['judge_outcomes'])}",
		f"Repairs {dict(stats['repairs'])}  Epic decisions {dict(stats['human_decisions'])}",
		f"Repeat visits {stats['repeat_visits']}  Repair model overrides {display(stats['repair_overrides'])}"]
	if stats["mutations"]["outcomes"]:
		output.append(f"Mutants {dict(stats['mutations']['outcomes'])}  Score {display(stats['mutations']['score'])}")
	for name, counts in stats["checks"].items():
		output.append(f"{name}: " + ", ".join(f"{key} {count}" for key, count in counts.items()))
	output += [f"{name}: ran with the home's built programs, older than the topic's change of {', '.join(files)}"
		for name, files in stats.get("older_builds", {}).items()]
	return output + environmentLines(stats.get("environment", [])) + greenLines(stats.get("green", []))


def greenLines(items):
	output = ["Test cases that pass on the base commit:"] if items else []
	for item in items:
		if "proven" not in item:
			output.append(f"  {item['case']}: not run with a mutant")
		elif item["proven"]:
			output.append(f"  {item['case']}: proven: {item['detail']}")
		else:
			judged = f"; flow judge: {item['judged']} ({item['reason']})" if "judged" in item else ""
			output.append(f"  {item['case']}: not proven: {item['detail']}{judged}")
	return output


def environmentLines(items):
	output = []
	for item in items:
		ended = f"run of {item['head'][:12]} {item['outcome']} in {item['seconds']}s, " if "outcome" in item else ""
		output.append(f"Environment tests {item['kind']}: {ended}approved {item['approved_at']}")
		output += [f"  {case['id']} {case['mode']} ({case['reason']})" for case in item["cases"]]
		output += [f"  {case['id']} removed ({case['reason']})" for case in item.get("removed", [])]
	return output


def builderModels(attempts):
	"""Both roles must have observable model IDs for the Haiku cohort."""
	builders = [a for a in attempts if a["role"] in ("qa", "developer")]
	if len({a["role"] for a in builders}) != 2 or any(not a["models"] for a in builders):
		return None
	return all(model.startswith("claude-haiku-") for a in builders for model in a["models"])


def delivery(rows, stats):
	"""Use only observed attempts and completed work. A missing observation stays unknown."""
	last = rows[-1]
	completed = last["event"] == "end" and last["outcome"] in ("approved", "accepted") and not last["next"]
	first = None
	if completed and last["outcome"] == "approved" and "code_reviewer" in stats["checks"]:
		first = cleanPass(rows, stats)
	haiku = builderModels(stats["attempts"]) if stats["usage_current"] else None
	return {"completed": completed, "first_pass": first, "haiku_first_pass": haiku and first}


def cleanPass(rows, stats):
	if any(stats[k] for k in ("repairs", "repeat_visits", "repair_overrides", "decision_pauses")) or stats["invocations"]["resume"]:
		return False
	if any(row.get("stopped") or row["event"] in ("interrupt", "error") for row in rows):
		return False
	return all(set(counts) <= {"pass", "skipped"} for counts in stats["checks"].values())


def taskSummary(children):
	"""The denominator includes all distinct launched Features, including missing histories."""
	known = [s for s in children if s]
	counts = {key: sum(s[key] is True for s in known) for key in ("completed", "first_pass", "haiku_first_pass")}
	counts["launched"] = len(children)
	counts["missing_history"] = len(children) - len(known)
	counts.update(unknownCounts(known, counts["missing_history"]))
	counts["with_repairs"] = sum(bool(s["repairs"]) for s in known)
	counts["with_repeat_visits"] = sum(bool(s["repeat_visits"]) for s in known)
	counts["with_repair_override"] = sum(bool(s["repair_overrides"]) for s in known)
	counts["usage_complete"] = all(costAvailable(task) for task in known)
	counts.update(taskRates(counts))
	counts["checks"] = combinedChecks(known)
	counts["judge_outcomes"] = sum((s["judge_outcomes"] for s in known), Counter())
	return counts


def unknownCounts(known, missing):
	fields = {"first_pass": "first_pass", "haiku_first_pass": "haiku_first_pass", "overrides": "repair_overrides"}
	return {"unknown_" + name: missing + sum(s[field] is None for s in known) for name, field in fields.items()}


def taskRates(counts):
	rates = {}
	for key, missing in (("first_pass", "unknown_first_pass"), ("with_repairs", "missing_history"),
			("with_repair_override", "unknown_overrides")):
		measured = counts["launched"] - counts[missing]
		rates[key + "_rate"] = counts[key] / measured if measured else None
	return rates


def combinedChecks(known):
	checks = {}
	for stats in known:
		for name, counts in stats["checks"].items():
			checks.setdefault(name, Counter()).update(counts)
	return checks


def fixedCost(tokens, rates):
	if not rates or tokens["writes_unknown"] or min(tokens.values()) < 0:
		return None
	short = tokens["cache_write"] - tokens["writes_1h"]
	if short < 0:
		return None
	return run_cost.priceTokens(tokens, rates, short, tokens["writes_1h"])



def reprice(data, target, prices):
	"""Compare the same measured tokens under three rate schedules, only when they reconcile."""
	stats = data["advanced"]
	if not stats or not data["usage"] or not stats["attempts"] or not stats["usage_current"]:
		return None
	return priceAttempts(stats["attempts"], data["usage"]["total"]["tokens"], target, prices)


def priceAttempts(attempts, tokens, target, prices):
	if target not in prices:
		return None
	totals = {"observed_mix": 0, "builders_replaced": 0, "all_replaced": 0}
	observed = Counter()
	for attempt in attempts:
		if not attempt["models"]:
			return None
		for model, counts in attempt["models"].items():
			observed.update(counts)
			cost = fixedCost(counts, prices.get(model))
			other = fixedCost(counts, prices[target])
			if cost is None or other is None:
				return None
			totals["observed_mix"] += cost
			totals["builders_replaced"] += other if attempt["role"] in ("qa", "developer") else cost
			totals["all_replaced"] += other
	if any(observed[k] != v for k, v in tokens.items()):
		return None
	return totals


def costAvailable(stats):
	return bool(stats and stats["usage_current"] and stats["attempts"]
		and all(a.get("usage_observed") for a in stats["attempts"]))


def unitCost(report):
	"""Count the whole accepted Epic, including planning and repairs, once."""
	usage = report["combined_usage"]
	total = usage["known_total"]
	completed = report["tasks"]["completed"]
	if report["outcome"] != "accepted" or not completed or usage["missing_runs"]:
		return None
	if not total or total["unpriced_messages"] or report["tasks"]["missing_history"]:
		return None
	if not report["tasks"]["usage_complete"] or not costAvailable(report["metrics"]["advanced"]):
		return None
	return total["usd"] / completed


def taskLines(tasks):
	lines = [f"Feature tasks: {tasks['completed']}/{tasks['launched']} completed, {tasks['missing_history']} missing histories"]
	for key, missing in (("first_pass", "unknown_first_pass"), ("haiku_first_pass", "unknown_haiku_first_pass"),
			("with_repairs", "missing_history"), ("with_repair_override", "unknown_overrides")):
		measured = tasks["launched"] - tasks[missing]
		value = f"{tasks[key]}/{measured} observed" if measured else "unavailable"
		lines.append(f"{key}: {value}, {tasks[missing]} unknown")
	lines.append(f"Feature judge outcomes: {dict(tasks['judge_outcomes'])}")
	for gate, counts in tasks["checks"].items():
		lines.append(f"Features · {gate}: {dict(counts)}")
	return lines
