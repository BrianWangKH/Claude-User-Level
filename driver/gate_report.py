"""What the Rust gates print, read in one way: one JSON object on stdout, its problems naming why a run failed.

A result counts only with a whole report (contractProblem): of the gate that was called, with the status its exit code says,
and with every list there as a list. A missing key, null, false or {} is not "nothing found".

Their stderr can hold notices of a run that worked as well as of one that failed (the suite ledger's, for example), so it
never stands in for the problems of the report.
"""

import json


def parseReport(text):
	"""The JSON object the binary printed, or None when the text is not one."""
	try:
		report = json.loads(text)
	except ValueError:
		return None
	return report if isinstance(report, dict) else None


def contractProblem(report, gate, status, empty=(), lists=()):
	"""What breaks the contract of a report of gate with status, every fault named; "" when it is whole. empty: the keys that
	must be there as an empty list; lists: the keys that must be there as a list of objects."""
	if report is None:
		return "stdout is not one JSON object"
	faults = []
	for key, expected in (("gate", gate), ("status", status)):
		if key not in report:
			faults.append(f"{key} is missing")
		elif report[key] != expected:
			faults.append(f"{key} is {json.dumps(report[key])}, not {json.dumps(expected)}")
	for key in (*empty, *lists):
		if key not in report:
			faults.append(f"{key} is missing")
		elif not isinstance(report[key], list):
			faults.append(f"{key} is not a list: {json.dumps(report[key])}")
		elif key in empty and report[key]:
			faults.append(f"{key} is not empty: {json.dumps(report[key], sort_keys=True)}")
		elif not all(isinstance(item, dict) for item in report[key]):
			faults.append(f"{key} is not a list of objects: {json.dumps(report[key])}")
	return "; ".join(faults)


def warningsProblem(report):
	"""What is wrong with the warnings of a skipped report, "" when it names what was not checked: a skip lets the gate pass,
	so it never does without saying so."""
	warnings = report.get("warnings")
	if isinstance(warnings, list) and warnings and all(isinstance(w, str) and w for w in warnings):
		return ""
	return "skipped with no warning (warnings is not a list of texts)"


def problemText(done):
	"""Why a run failed: the problems of its report, else its stderr, else its stdout."""
	report = parseReport(done.stdout)
	problems = report.get("problems") if report is not None else None
	if isinstance(problems, list) and problems:
		return "; ".join(str(problem) for problem in problems)
	return done.stderr.strip() or done.stdout.strip() or "no output"
