"""The proof that an ordinary test which passes on the base commit can fail: the code reviewer's mutants for it.

The red-check lists such cases (green cases) instead of refusing them. A green test may be a good test of behavior the base
has, or one that checks nothing. The code reviewer reads each one and names one-line changes of the implementation that must
make it fail (the report's GREEN-MUTANTS); prove runs them:
1. The listed cases once on the base with the topic's tests, no mutant: which instances are green now, and how long a run takes.
   The tests or the base may have changed since the red-check. A case that is red there by itself needs no mutant, and no
   mutant could prove it.
2. Each mutant in a copy of its own, with the cases named for it. The copy and the reading of the report are the red-check's, so
   red means the same: a failure by assertion. A crash, an error, a skip or an ended run proves nothing.
A case is proven when an instance that was green in 1 is red in 2, for at least one of its mutants. Any other case is a survivor
and goes the way of every surviving mutant, with the reason. A mutant in a test file or a test setting is refused: it would
prove the test with itself. Why the base and not HEAD: the case is known to be green there, and no coverage run is needed.
What depends on the language is in one object (runsOf): where the cases are, and how each ends in a copy (PytestRuns here,
red_language.Runs for any other).

A run with a mutant has a time limit, inside the sandbox (driver_green_timeout_command): the changed line may never end.
Fails: closed. A copy or a sandbox that can't be made is an error, never a pass and never a survivor.
"""

import ast
import os
import time
from functools import partial
from typing import NamedTuple

from driver import config, mutation_gate, path_rules, red_cases, red_check, red_language, topic_language

PASS, BLOCK, ERROR = red_check.PASS, red_check.BLOCK, red_check.ERROR


class ProofResult(NamedTuple):
	status: str
	message: str  # the survivors' lines on a block, the reason on an error, "" on a pass
	survivors: tuple = ()  # one item per case that is not proven: file, line, kind (as a mutation survivor's), case, text
	cases: tuple = ()  # every case: {"case", "proven", "detail"}, for the execution report


class Refused(red_check.NoVerdict):
	"""A mutant that can't be used: nothing ran with it."""


class Proof:
	"""What is known of each case during one proof."""

	def __init__(self, lines):
		self.lines = lines  # case id -> the line of its def
		self.details = {case: [] for case in lines}
		self.proven = {}

	def result(self):
		cases = [{"case": case, "proven": case in self.proven, "detail": self.proven.get(case) or self.reasonOf(case)} for case in self.lines]
		survivors = tuple(survivorOf(item["case"], self.lines[item["case"]], item["detail"]) for item in cases if not item["proven"])
		message = mutation_gate.blockMessage(survivors) if survivors else ""
		return ProofResult(BLOCK if survivors else PASS, message, survivors, tuple(cases))

	def reasonOf(self, case):
		return "; ".join(self.details[case]) or textOf("driver_green_no_mutant_text")


def textOf(key):
	return config.driverValue(key)


def survivorOf(case, line, reason):
	"""The case as a mutation survivor. Its kind carries the test's name, so the flow judge's equivalent line can name it."""
	path, _, name = case.partition("::")
	kind = f"{textOf('driver_green_survivor_kind')}:{'_'.join(name.split())}"  # the equivalent line is split at spaces
	item = {"file": path, "line": line, "kind": kind, "case": case}
	return {**item, "text": textOf("driver_green_survivor_text").format(reason=reason, **item)}


def linesOf(cwd, cases):
	"""{case id: the line of its def} of the cases that are still in cwd: one the topic took out needs no proof."""
	lines = {}
	for path in dict.fromkeys(case.split("::")[0] for case in cases):
		source = os.path.join(cwd, path)
		if os.path.isfile(source):
			with open(source, encoding="utf-8") as handle:
				lines.update({case: nodes[-1].lineno for case, nodes in red_cases.testsOf(path, ast.parse(handle.read(), filename=path))})
	return {case: lines[case] for case in dict.fromkeys(cases) if case in lines}


class PytestRuns:
	"""The runs of pytest's cases. run(check): injected for tests."""

	def __init__(self, cwd, base, files, run=red_check.resultsOf):
		self.cwd, self.base, self.files, self.run = cwd, base, files, run

	def lines(self, cases):
		return linesOf(self.cwd, cases)

	def verdicts(self, cases, edit=None, prefix=()):
		check, reason = red_check.checkOf(self.cwd, self.base, self.files, cases, textOf("driver_minor_fix_coverage_language"))
		if check is None:
			raise red_check.RedError(reason)  # the red-check listed the cases with this command
		results = self.run(check._replace(edit=edit, prefix=prefix))
		return {case: red_check.verdictsOf(case, check.files, results) for case in cases}


def runsOf(cwd, base, language, **injected):
	"""The runs in language (a topic_language.Language): lines(cases) is {case: its line} of those the topic still has, and
	verdicts(cases, edit, prefix) is {case: {instance: (verdict, detail)}} of one run on the base (red_check.Check says what edit and
	prefix are). injected: for tests."""
	files = red_cases.topicTestFiles(cwd, base, red_cases.testGuard(cwd, base))
	if red_language.isPytest(language):
		return PytestRuns(cwd, base, files, **injected)
	return red_language.Runs(cwd, base, files, language, **injected)


def standing(cwd, base, cases):
	"""The cases the topic at cwd still has."""
	return list(runsOf(cwd, base, topic_language.languageAt(cwd, base)).lines(cases)) if cases else []


def shown(mutant):
	return textOf("driver_green_mutant_text").format(**{**mutant, "original": mutant["original"].strip(), "mutated": mutant["mutated"].strip()})


def applied(mutant, guard):
	"""The edit that puts the mutant into a copy of the base. Refused when the path is a test's or leaves the copy, or when the
	line is not the mutant's original text there."""
	def edit(copyDir):
		path = mutant["file"]
		if path_rules.matchesAny(os.path.normpath(path), guard["tests"] + guard["qaConfig"]):
			raise Refused(textOf("driver_green_test_file_text"))
		target = os.path.join(copyDir, path)
		if os.path.realpath(target) != os.path.join(os.path.realpath(copyDir), os.path.normpath(path)):
			raise Refused(textOf("driver_green_link_text"))
		problems = mutation_gate.mutantProblems(copyDir, [mutant])
		if problems:
			raise Refused("; ".join(problems))
		with open(target, encoding="utf-8", newline="") as handle:
			lines = handle.read().split("\n")
		index = mutant["line"] - 1
		lines[index] = mutant["mutated"] + ("\r" if lines[index].endswith("\r") else "")
		with open(target, "w", encoding="utf-8", newline="") as handle:
			handle.write("\n".join(lines))

	return edit


def limitOf(seconds):
	"""The whole seconds a run with a mutant may take, from the time of the run without one."""
	return int(seconds * config.homeValue("quality", "mutation_timeout_factor")
		+ config.homeValue("quality", "mutation_timeout_min_extra_seconds")) + 1


class Verdicts:
	"""How the instances of one case ended in one run. only: the instances that count, all without it."""

	def __init__(self, ended, only=None):
		verdicts = {name: verdict for name, verdict in ended.items() if only is None or name in only}
		self.passing = {name for name, (verdict, _) in verdicts.items() if verdict == red_check.PASSED}
		self.red = any(verdict == red_check.RED for verdict, _ in verdicts.values())
		self.faults = "; ".join(f"{name}: {detail}" for name, (_, detail) in ended.items() if detail)
		if only is not None and only - ended.keys():
			self.faults = "missing results: " + ", ".join(sorted(only - ended.keys()))
		elif not verdicts:
			self.faults = "no result in the report"


def greenInstances(proof, ended):
	"""{case: its instances that are green without a mutant}. A case that is red by itself is settled here; an error or a skip
	leaves it without a verdict."""
	green = {}
	for case, own in ended.items():
		verdicts = Verdicts(own)
		if verdicts.faults:
			proof.details[case].append(textOf("driver_green_base_run_text").format(reason=verdicts.faults))
		elif verdicts.passing:
			green[case] = verdicts.passing
		else:
			proof.proven[case] = textOf("driver_green_red_text")
	return green


def tryMutant(proof, runs, green, mutant, seconds, guard):
	"""One run with the mutant, over the cases named for it that are green."""
	named = [case for case in dict.fromkeys(mutant["cases"]) if case in green]
	if not named:
		return
	failed = partial(textOf("driver_green_failed_run_text").format, mutant=shown(mutant), seconds=seconds)
	try:
		ended = runs.verdicts(named, applied(mutant, guard), (*textOf("driver_green_timeout_command"), str(seconds)))
	except red_check.NoVerdict as error:
		for case in named:
			proof.details[case].append(failed(reason=error))
		return
	for case in named:
		verdicts = Verdicts(ended[case], only=green[case])
		if verdicts.faults:
			proof.details[case].append(failed(reason=verdicts.faults))
		elif verdicts.red:
			proof.proven.setdefault(case, shown(mutant))
		else:
			proof.details[case].append(textOf("driver_green_stayed_text").format(mutant=shown(mutant)))


def proofOf(runs, lines, mutants, guard):
	"""The Proof of the cases of lines (runs.lines)."""
	proof, started = Proof(lines), time.monotonic()
	try:
		green = greenInstances(proof, runs.verdicts(list(lines)))
	except red_check.NoVerdict as error:
		for case in lines:
			proof.details[case].append(textOf("driver_green_base_run_text").format(reason=error))
		return proof
	seconds = limitOf(time.monotonic() - started)
	for mutant in mutants:
		tryMutant(proof, runs, green, mutant, seconds, guard)
	return proof


def prove(cwd, base, cases, mutants, language, **injected):
	"""The ProofResult of the green cases in cwd, a clean checkout of the topic's HEAD. base: the base commit. mutants: the code
	reviewer's (green-mutant-schema.json). language, injected: runsOf's."""
	try:
		runs = runsOf(cwd, base, language, **injected)
		lines = runs.lines(cases)
		if not lines:
			return ProofResult(PASS, "")
		return proofOf(runs, lines, mutants, red_cases.testGuard(cwd, base)).result()
	except Exception as error:  # fail closed: any failure here is an error, never a pass
		return ProofResult(ERROR, f"{textOf('driver_green_error_prefix')}{type(error).__name__}: {error}")
