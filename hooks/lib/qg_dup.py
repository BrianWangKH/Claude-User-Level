"""Duplicate-block rule of the static gate (qg_shape.duplicateRule is its DIFF_RULES entry; gates/static-gate.py runs it).

A block of dup_window_lines normalized lines that a change added or changed and that also stands somewhere else in
the working tree (same language) is a finding. Per file, in this order: qg_complexity.mask blanks comments and string
contents, a line is stripped and its whitespace runs collapse, empty lines go; then the lines of the profile's import_line statements (whole statements, a multi-line import included),
lines without an identifier (a profile literal such as True is none) and "common" lines (in at least max(dup_common_min_files_count, dup_common_pct of the
files) files) are removed, so their neighbours close up. A window is K consecutive kept lines; it is judged only when
all its lines are changed (legacy duplicates never block). Judged windows with a match (another file, or a disjoint
span of the same file) that follow each other form one run and one finding. A `<line_comment> dup-ok: <reason>`
marker releases a run (trailing: on a line of the run; own line: directly above it); no reason, or more than
marker_new_max new markers, is a finding of its own.
Reads: every tracked and untracked file of each changed language (git ls-files; changed files from context["texts"],
  the others through qg_common.readText), the repo exclude, the profiles of qg_langs.json (import_line, line_comment).
Writes: nothing.
Output: findings [{"rule": "duplicate_block" | "dup_marker" | "measure", "text": <message line>}].
Fails: closed — a changed file that cannot be normalized is a "measure" finding, the gate's deadline raises
  qg_common.DeadlineReached (the check didn't finish, never a pass); a corpus file that cannot be read or normalized
  is skipped (it can only hide a finding, never cause one).
"""
import os
import re
from collections import Counter, defaultdict

import homepath  # noqa: F401  (config/ and the hooks/ role directories on sys.path)
import qg_common
import qg_complexity
import qg_imports

RULE = "duplicate_block"
MARKER_RULE = "dup_marker"
IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
WORD = re.compile(r"\w")
MARKER_TAG = "dup-ok:"


# --- lines ------------------------------------------------------------------------------------------------

def normalize(text, profile):
	"""[(line number, line)] of the masked text, each line stripped and its whitespace collapsed, empty lines out."""
	out = []
	for number, line in enumerate(qg_complexity.mask(text, profile).splitlines(), 1):
		squeezed = " ".join(line.split())
		if squeezed:
			out.append((number, squeezed))
	return out


def hasName(line, literals):
	"""Whether the line has a word that is no literal of the profile (True, false ... do not name anything)."""
	return any(word not in literals for word in IDENTIFIER.findall(line))


def importLineNumbers(text, profile):
	"""The 1-based numbers of every line of an import statement of the text (qg_imports.statementExtents: the lines of a
	multi-line statement, name lines and closing line included), empty for a profile without import_line."""
	if not profile.get("import_line"):
		return set()
	masked = qg_complexity.mask(text, profile)
	return {number + 1 for first, last in qg_imports.statementExtents(masked, profile) for number in range(first, last + 1)}


def baseLines(text, profile):
	"""normalize without the lines of the import statements (the profile's import_line, whole statements) and the lines
	whose only words, if any, are the profile's literals."""
	imports = importLineNumbers(text, profile)
	literals = {word for pair in profile.get("literals") or [] for word in pair}
	return [(number, line) for number, line in normalize(text, profile)
		if hasName(line, literals) and number not in imports]


def keptLines(text, profile, common):
	"""baseLines without the common lines (a set of normalized lines)."""
	return [(number, line) for number, line in baseLines(text, profile) if line not in common]


def commonLines(linesByFile, percent, minFiles):
	"""The lines that occur in at least max(minFiles, ceil(percent of the files)) distinct files of {path: [lines]}."""
	threshold = max(minFiles, -(-percent * len(linesByFile) // 100))
	counts = Counter(line for lines in linesByFile.values() for line in set(lines))
	return {line for line, count in counts.items() if count >= threshold}


def windows(kept, size):
	"""[(key, first line, last line)] of every size consecutive lines of a keptLines list; the key is the tuple of the
	size strings, so keys are equal exactly when the strings are."""
	lines = [line for _, line in kept]
	return [(tuple(lines[i:i + size]), kept[i][0], kept[i + size - 1][0]) for i in range(len(kept) - size + 1)]


# --- markers ----------------------------------------------------------------------------------------------

def markersOf(text, profile):
	"""[{line, valid, trailing}] of the dup-ok markers: found on the string-masked text (a marker inside a string or a
	docstring is none); valid = a word character follows the tag; trailing = code stands before it on its line."""
	comment = profile.get("line_comment")
	if not comment:
		return []
	tag = re.compile(re.escape(comment) + r"\s*" + re.escape(MARKER_TAG))
	lines = text.splitlines()
	masked = qg_complexity.mask(text, {**profile, "line_comment": None, "block_comment": None}).splitlines()
	out = []
	for number, line in enumerate(masked, 1):
		found = tag.search(line)
		if found:
			out.append({"line": number, "valid": bool(WORD.search(lines[number - 1][found.end():])),
				"trailing": bool(line[:found.start()].strip())})
	return out


def markReleases(mark, run, numbers):
	"""Whether a valid marker releases the run: a trailing one on a line of the run; an own-line one at or before the
	run's last line with no kept line strictly between it and the run's first line."""
	if not mark["valid"]:
		return False
	line = mark["line"]
	if mark["trailing"]:
		return run["first"] <= line <= run["last"]
	low, high = sorted((line, run["first"]))
	return line <= run["last"] and not any(low < number < high for number in numbers)


# --- corpus -----------------------------------------------------------------------------------------------

def stopIfLate():
	left = qg_common.remaining()
	if left is not None and left <= 0:
		raise qg_common.deadlineError(RULE)


def corpusPaths(context, lang, languageOf):
	"""The regular, non-symlink, non-excluded files of the language: tracked plus untracked."""
	root = context["root"]
	listed = set(qg_common.git(root, "ls-files", "-z").split("\0")) | set(qg_common.untracked(root))
	out = []
	for path in sorted(p for p in listed if p and languageOf(p, context["langs"]) == lang):
		full = os.path.join(root, path)
		if os.path.isfile(full) and not os.path.islink(full) and not qg_common.isExcluded(path, context["exclude"]):
			out.append(path)
	return out


def loadFiles(context, lang, paths):
	"""({path: baseLines}, {path: markers of a changed file}, findings): a changed file's text is the context's, any
	other file is read from disk; the deadline is asked before each file."""
	profile, changed = context["langs"][lang], context["changes"][lang]
	files, marks, found = {}, {}, []
	for path in paths:
		stopIfLate()
		try:
			text = context["texts"][path] if path in changed else qg_common.readText(context["root"], path)
			files[path] = baseLines(text, profile)
			if path in changed:
				marks[path] = markersOf(text, profile)
		except Exception as error:  # a corpus file is skipped; a changed file the engine can't read is a finding
			files.pop(path, None)
			if path in changed:
				found.append({"rule": "measure", "text": f"{path}: can't check for duplicates ({str(error)[:200]})"})
	return files, marks, found


# --- runs -------------------------------------------------------------------------------------------------

def placesOf(path, window, index):
	"""The windows of the index with the window's key whose span does not overlap it (another file always counts)."""
	key, first, last = window
	return [place for place in index[key] if place[0] != path or place[2] < first or place[1] > last]


def fileRuns(path, kept, wins, changed, index, size):
	"""[{path, first, last, count, starts, other}] of one changed file: each run is consecutive judged windows (all
	lines changed) that have a match; other is the earliest match of the first window in (path, line) order."""
	runs, run = [], None
	for i, window in enumerate(wins):
		judged = all(number in changed for number, _ in kept[i:i + size])
		others = placesOf(path, window, index) if judged else []
		if not others:
			run = None
		elif run is None:
			run = {"path": path, "first": window[1], "last": window[2], "count": size, "starts": [window[1]], "other": min(others)}
			runs.append(run)
		else:
			run["last"], run["count"] = window[2], run["count"] + 1
			run["starts"].append(window[1])
	return runs


def reportable(runs, marks, kept):
	"""The runs that give a finding: not released by a marker, and not a later copy of an earlier unreleased run (that
	one's finding already names both places)."""
	free = [run for run in runs if not any(markReleases(mark, run, [n for n, _ in kept[run["path"]]]) for mark in marks[run["path"]])]
	live = {(run["path"], start) for run in free for start in run["starts"]}
	return [run for run in free if not (run["other"][:2] in live and run["other"][:2] < (run["path"], run["first"]))]


def runFinding(run, profile):
	text = f"{run['path']}:{run['first']}: {run['count']} lines repeat {run['other'][0]}:{run['other'][1]} — extract a shared function"
	comment = profile.get("line_comment")
	if comment:
		text += f', or mark an intended copy with "{comment} {MARKER_TAG} <reason>"'
	return {"rule": RULE, "text": text}


def languageFindings(context, lang, languageOf):
	"""(findings, new markers) of one language's changed files."""
	limits, changed = context["limits"], context["changes"][lang]
	paths = sorted(set(corpusPaths(context, lang, languageOf)) | set(changed))
	files, marks, found = loadFiles(context, lang, paths)
	common = commonLines({path: [line for _, line in lines] for path, lines in files.items()},
		limits["dup_common_pct"], limits["dup_common_min_files_count"])
	kept = {path: [(number, line) for number, line in lines if line not in common] for path, lines in files.items()}
	wins = {path: windows(lines, limits["dup_window_lines"]) for path, lines in kept.items()}
	index = defaultdict(list)
	for path, ones in wins.items():
		for key, first, last in ones:
			index[key].append((path, first, last))
	runs = []
	for path in sorted(marks):
		runs += fileRuns(path, kept[path], wins[path], changed[path], index, limits["dup_window_lines"])
	found += [runFinding(run, context["langs"][lang]) for run in reportable(runs, marks, kept)]
	fresh = [(path, mark) for path in sorted(marks) for mark in marks[path] if mark["line"] in changed[path]]
	found += [{"rule": MARKER_RULE, "text": f"{path}:{mark['line']}: dup-ok marker without a reason"} for path, mark in fresh if not mark["valid"]]
	return found, len(fresh)


def findings(context, languageOf):
	"""The rule over a gate context ({texts, changes, base, limits, langs} plus root and exclude): [{rule, text}]."""
	out, count = [], 0
	for lang in sorted(context["changes"]):
		if context["changes"][lang]:
			found, fresh = languageFindings(context, lang, languageOf)
			out += found
			count += fresh
	maximum = context["limits"]["marker_new_max"]
	if count > maximum:
		out.append({"rule": MARKER_RULE, "text": f"{count} new {MARKER_TAG[:-1]} markers; at most {maximum} per change"})
	return out
