"""The CRAP step of the driver: pure maths over two earlier results, no CLI, no source parsing.

The inputs are the static facts file (written by `lint-gate own --repo DIR --facts FILE`, static_gate.scanChanges) and the
coverage report (written by `coverage-gate --out FILE`, coverage_gate.runCoverageGate). The rules are the Rust CRAP
gate's, ported exactly from hooks/lib/crap-gate-core/src/judge.rs:
- judgedFunctions = judged_functions (judge.rs:30-47): a function a changed line touches, and not one whose base function
  of the same name is over ccn_max (its growth is the static gate's). A name the base holds twice: the last one counts.
- crapValue = crap_value (judge.rs:50-53): ccn^2 * (1 - cov)^3 + ccn.
- crapFindings = crap_findings (judge.rs:120-152): executable = the function's lines that are in the report and not
  marked; a function with no executable line is not judged; a CRAP over crap_max is a finding, in the message judge.rs
  formats.
- Rule 3 (judge.rs:106-111, file_findings): a changed line the report counts 0 and that is not marked; one finding per file.
- Rule 4 (Python only): markers on changed lines, each without a reason is a finding,
  and the count of markers on changed lines over marker_new_max is one more. The facts file gives every marker's line and
  has_reason; a facts file without the markers key is an error.
- Rule 5 (judge.rs:154-162, unmeasured_finding): a changed file the coverage run left out (coverage_missing), when the
  targets come from the diff (coverage_derives_targets). Otherwise such a file is named in the result's note only.
The rules are judged in this order: per file rule 2 then rule 3 or rule 5, then rule 4 over all files.
A file the repo's guard file names (.claude/guard-paths.json tests and qaConfig, at the diff base) is not judged by any of
these rules: lint-gate marks it guarded in the facts file. Facts without the mark are judged; a mark that is not true or
false is an error.
The limits come from config/home.json quality (ccn_max, crap_max, marker_new_max), overridden by the repo's
.claude/quality-gates.json limits at the base commit, read as the Rust gates read them (static-gate-core gate/evaluate.rs,
the limits merge). Every name of a file or key comes from config/home.json driver section; nothing is hard-coded.
"""

import json
from typing import NamedTuple

from driver import config, git

PASS = "pass"
BLOCK = "block"
ERROR = "error"
SKIPPED = "skipped"


class CrapResult(NamedTuple):
	status: str
	message: str  # the findings on block; empty otherwise
	note: str  # files not judged (not in the coverage report); empty when there are none


class CrapInputError(Exception):
	"""A facts file or a coverage report that cannot be read, is not JSON, or has the wrong shape."""


class LimitsError(Exception):
	"""The repo's quality file cannot be read, or sets a limit the driver refuses."""


def isInt(value):
	return isinstance(value, int) and not isinstance(value, bool)


def isStr(value):
	return isinstance(value, str)


def isBool(value):
	return isinstance(value, bool)


def isList(check):
	return lambda value: isinstance(value, list) and all(check(item) for item in value)


def hasFields(item, checks):
	"""True when item is a dict whose values pass the check of each key in checks."""
	return isinstance(item, dict) and all(check(item.get(key)) for key, check in checks.items())


FUNCTION_NOW = {"name": isStr, "ccn": isInt, "start_line": isInt, "end_line": isInt}
FUNCTION_BASE = {"name": isStr, "ccn": isInt}
FILE_FACTS = {"path": isStr, "changed_lines": isList(isInt), "marked_lines": isList(isInt),
	"functions_now": isList(lambda item: hasFields(item, FUNCTION_NOW)),
	"functions_base": isList(lambda item: hasFields(item, FUNCTION_BASE))}
MARKER = {"line": isInt, "has_reason": isBool}
GUARDED = "guarded"
FILE_MARKERS = {"markers": isList(lambda item: hasFields(item, MARKER))}


def readJson(path, label):
	try:
		with open(path, encoding="utf-8") as handle:
			return json.load(handle)
	except OSError as error:
		raise CrapInputError(f"crap-gate: cannot read {label} {path}: {error}") from error
	except ValueError as error:
		raise CrapInputError(f"crap-gate: {label} {path} is not JSON: {error}") from error


def loadFacts(path):
	"""The files of a static facts file (lint-gate own's --facts shape); CrapInputError when the shape is wrong. A file with
	no markers key is facts from before rule 4: an error, never read as having no markers."""
	data = readJson(path, "facts file")
	if not hasFields(data, {"files": isList(lambda item: hasFields(item, FILE_FACTS))}):
		raise CrapInputError(f"crap-gate: facts file {path} does not have the static facts shape")
	for file in data["files"]:
		if "markers" not in file:
			raise CrapInputError(f"crap-gate: facts file {path}: {file['path']} has no markers key (the facts predate rule 4; "
				"rerun the static gate)")
		if not isBool(file.get(GUARDED, False)):
			raise CrapInputError(f"crap-gate: facts file {path}: {file['path']}: {GUARDED} is not true or false")
	if not all(hasFields(file, FILE_MARKERS) for file in data["files"]):
		raise CrapInputError(f"crap-gate: facts file {path} does not have the static facts shape")
	return data["files"]


def loadCoverage(path):
	"""The coverage report as {file: {line: hits}} with int lines and hits; CrapInputError when the shape is wrong."""
	data = readJson(path, "coverage report")
	if isinstance(data, dict):
		data.pop("schema", None)  # the report's schema field (hooks/gates/coverage_gate.py), not a file
	if not isinstance(data, dict) or not all(isinstance(lines, dict) for lines in data.values()):
		raise CrapInputError(f"crap-gate: coverage report {path} is not an object of per-file line hits")
	cover = {}
	for file, lines in data.items():
		try:
			hits = {int(line): count for line, count in lines.items()}
		except ValueError as error:
			raise CrapInputError(f"crap-gate: coverage report {path}: {file} has a line number that is not an integer") \
				from error
		if not all(isInt(count) for count in hits.values()):
			raise CrapInputError(f"crap-gate: coverage report {path}: {file} has a hit count that is not an integer")
		cover[file] = hits
	return cover


def judgedFunctions(changed, now, base, ccnMax):
	"""The functions CRAP judges (judge.rs judged_functions): a changed line inside it, and no base function of the same
	name over ccnMax. base is a list of {name, ccn}; a repeated name keeps its last ccn (a dict, as in the Rust map)."""
	baseCcn = {function["name"]: function["ccn"] for function in base}
	judged = []
	for function in now:
		start, end = function["start_line"], function["end_line"]
		if start > end or not any(start <= line <= end for line in changed):
			continue
		if function["name"] in baseCcn and baseCcn[function["name"]] > ccnMax:
			continue
		judged.append(function)
	return judged


def crapValue(ccn, cov):
	"""CRAP = ccn^2 * (1 - cov)^3 + ccn (judge.rs crap_value)."""
	return ccn * ccn * (1 - cov) ** 3 + ccn


def crapFindings(path, functions, cover, marked, crapMax):
	"""One finding per judged function whose CRAP is over crapMax (judge.rs crap_findings). cover is {line: hits} for
	the file; a function with no executable line (in the report and not marked) is not judged."""
	findings = []
	for function in functions:
		start, end = function["start_line"], function["end_line"]
		executable = [line for line in range(start, end + 1) if line in cover and line not in marked]
		if not executable:
			continue
		executed = sum(1 for line in executable if cover[line] > 0)
		cov = executed / len(executable)
		crap = crapValue(function["ccn"], cov)
		if crap > crapMax:
			findings.append(f"{function['name']} ({path}:{start}): CRAP {crap:.0f} > {crapMax} "
				f"(CCN {function['ccn']}, coverage {cov * 100:.0f}%); split it or delete untested branches")
	return findings


def lineRanges(numbers):
	"""Sorted numbers as runs: [3, 4, 5, 9] -> "3-5, 9" (qg_common.ranges; judge.rs text.rs ranges)."""
	numbers, parts, start = sorted(numbers), [], None
	for i, n in enumerate(numbers):
		if start is None:
			start = n
		if i + 1 == len(numbers) or numbers[i + 1] != n + 1:
			parts.append(str(start) if start == n else f"{start}-{n}")
			start = None
	return ", ".join(parts)


def neverExecuted(path, changed, cover, marked):
	"""Rule 3 (judge.rs file_findings): the changed lines the report counts 0 and that are not
	marked, as one finding. A line the report leaves out has no hits and is not named."""
	missed = [line for line in sorted(changed) if cover.get(line) == 0 and line not in marked]
	if not missed:
		return []
	return [f"{path}:{lineRanges(missed)}: changed, never executed by a test; delete, or mark with a reason"]


def unmeasuredFinding(path, commandHint=""):
	"""Rule 5 (judge.rs unmeasured_finding). The Python text ends with the coverage
	command's hint (qg_common.commandHint); the caller passes that text as commandHint (coverage_gate.commandHint), and it
	is appended after "; " exactly as the old message does. Empty commandHint: the text ends after the config file name."""
	configFile = config.driverValue("driver_quality_config_file")
	text = (f"{path}: changed, but the coverage run reported nothing for it, so none of its lines count as covered; "
		f"check the coverage config's omit and skip_empty, or add the path to \"exclude\" in {configFile}")
	return f"{text}; {commandHint}" if commandHint else text


def markerFindings(files, markerMax):
	"""Rule 4: a marker on a changed line without a reason, then the count of markers
	on changed lines over markerMax. Read over every file, the file's report entry or not."""
	findings, count = [], 0
	for file in files:
		changed = set(file["changed_lines"])
		for marker in sorted(file["markers"], key=lambda item: item["line"]):
			if marker["line"] not in changed:
				continue
			count += 1
			if not marker["has_reason"]:
				findings.append(f"{file['path']}:{marker['line']}: exclusion marker without a reason")
	if count > markerMax:
		findings.append(f"{count} new exclusion markers; at most {markerMax} per change")
	return findings


def judgeCrap(factsPath, coveragePath, ccnMax, crapMax, markerMax, missing=(), derivesTargets=False, commandHint=""):
	"""Judges the changed code of the facts file against the coverage report: rules 2 to 5 (module doc). missing is the
	coverage gate's list of requested paths the report left out; derivesTargets says whether those targets came from the
	diff (rule 5); commandHint is the coverage command's hint that ends the rule 5 message ("" adds nothing). A pass or a
	block is a CrapResult; an unreadable or malformed input is an error, never a pass."""
	try:
		files = [file for file in loadFacts(factsPath) if not file.get(GUARDED, False)]
		cover = loadCoverage(coveragePath)
	except CrapInputError as error:
		return CrapResult(ERROR, str(error), "")
	leftOut = set(missing or ())
	findings = []
	unmeasured = []
	for file in files:
		path, changed, marked = file["path"], set(file["changed_lines"]), set(file["marked_lines"])
		if path not in cover:
			if not changed:
				continue
			if derivesTargets and path in leftOut:
				findings.append(unmeasuredFinding(path, commandHint))
			else:
				unmeasured.append(path)
			continue
		judged = judgedFunctions(changed, file["functions_now"], file["functions_base"], ccnMax)
		findings += crapFindings(path, judged, cover[path], marked, crapMax)
		findings += neverExecuted(path, changed, cover[path], marked)
	findings += markerFindings(files, markerMax)
	note = f"crap-gate: not judged, not in the coverage report: {', '.join(unmeasured)}" if unmeasured else ""
	if findings:
		return CrapResult(BLOCK, "crap-gate findings:\n" + "\n".join(findings), note)
	return CrapResult(PASS, "", note)


def repoLimits(cwd, baseRef=None):
	"""The limits object of the repo's quality file at the base commit ({} when the file is not there). The base is
	git.baseCommit's, as git.readGuard reads it. A renamed limit or a file that is not a JSON object is an error."""
	base = git.baseCommit(cwd, baseRef)
	name = config.driverValue("driver_quality_config_file")
	done = git.run(cwd, "show", f"{base}:{name}")
	if done.returncode != 0:
		return {}
	try:
		repo = json.loads(done.stdout.decode("utf-8"))
	except ValueError as error:
		raise LimitsError(f"{name} is not valid JSON: {error}") from error
	if not isinstance(repo, dict):
		raise LimitsError(f"{name} is not a JSON object")
	limits = repo.get(config.driverValue("driver_quality_limits_key"), {})
	if not isinstance(limits, dict):
		raise LimitsError(f"{name}: the limits entry is not an object")
	for key in limits:
		if key in config.driverValue("driver_quality_renamed_keys"):
			raise LimitsError(f"{name}: limits.{key} was renamed; use the current quality limit name")
	return limits


def limitsOf(cwd, baseRef=None):
	"""(ccn_max, crap_max, marker_new_max) for the repo at cwd: home.json quality, with the repo's override laid over it."""
	overrides = repoLimits(cwd, baseRef)
	ccnMax = overrides.get("ccn_max", config.qualityValue("ccn_max"))
	crapMax = overrides.get("crap_max", config.qualityValue("crap_max"))
	markerMax = overrides.get("marker_new_max", config.qualityValue("marker_new_max"))
	if not isInt(ccnMax) or ccnMax <= 0:
		raise LimitsError(f"limit ccn_max must be a positive integer, got {ccnMax!r}")
	if not isInt(crapMax):
		raise LimitsError(f"limit crap_max must be an integer, got {crapMax!r}")
	if not isInt(markerMax):
		raise LimitsError(f"limit marker_new_max must be an integer, got {markerMax!r}")
	return ccnMax, crapMax, markerMax
