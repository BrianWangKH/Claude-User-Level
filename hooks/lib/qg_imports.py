"""Unused-import rule of the static gate (qg_shape.unusedImportRule is its DIFF_RULES entry; gates/static-gate.py runs it).

An import a change adds whose name the file never uses is a finding. One generic engine, no parser: the profile's
import_line finds the statements (continued while a bracket is open or a line ends in a backslash), import_names
{clause, item} (one, or a list of them: the first clause that matches the statement wins) give the names a statement binds, and a name is used when it is a whole word, not after a dot, of the
masked text (qg_complexity.mask: comments and string contents blank) outside every import statement, or inside a
replacement field (profile string_fields) of a string. A statement is exempt by profile import_exempt (searched in its
raw lines: a noqa marker, a __future__ import); a name listed by the profile's export_list (an __all__) is used.
Judged: only a name whose line is a changed line (legacy never blocks). A language whose profile has no import_names
has no rule.
Reads: context["texts"] of the changed files, the profiles of qg_langs.json (import_line, import_names, import_exempt,
  export_list, string_fields, line_comment).
Writes: nothing.
Output: findings [{"rule": "unused_import" | "measure", "text": <message line>}], one unused_import per name.
Fails: closed — a changed file that cannot be read is a "measure" finding, the gate's deadline raises
  qg_common.DeadlineReached (the check didn't finish, never a pass).
"""
import re
from bisect import bisect_right

import homepath  # noqa: F401  (config/ and the hooks/ role directories on sys.path)
import qg_common
import qg_complexity

RULE = "unused_import"
USE = re.compile(r"(?<![\w.])\w+")
WORD = re.compile(r"\w+")


# --- statements ---------------------------------------------------------------------------------------------

def statementEnd(lines, first):
	"""Index of the last line of the statement that starts at lines[first]."""
	depth, last = 0, first
	while last < len(lines):
		depth += qg_complexity.bracketDelta(lines[last])
		if (depth <= 0 and not lines[last].rstrip().endswith("\\")) or last + 1 >= len(lines):
			break
		last += 1
	return last


def importClauses(profile):
	"""The profile's import_names as a list of {clause, item}: it is one such mapping or a list of them."""
	spec = profile.get("import_names") or []
	return [spec] if isinstance(spec, dict) else list(spec)


def matchingClause(joined, profile):
	"""(match, item pattern) of the first clause of import_names that matches the statement text, or (None, None)."""
	for clause in importClauses(profile):
		if (match := re.search(clause["clause"], joined, re.DOTALL)):
			return match, re.compile(clause["item"])
	return None, None


def boundNames(lines, first, last, profile):
	"""[(name, line)] the statement lines[first..last] binds: line is the line (1-based) the item stands on. The first
	clause of import_names that matches the statement decides (importClauses)."""
	parts = [lines[k].strip().rstrip("\\").rstrip() for k in range(first, last + 1)]
	starts, offset = [], 0
	for part in parts:
		starts.append(offset)
		offset += len(part) + 1
	match, item = matchingClause(" ".join(parts), profile)
	if not match:
		return []
	names, cursor = [], match.start(1)
	for piece in match.group(1).split(","):
		bound = item.match(piece.strip())
		if bound:
			where = cursor + len(piece) - len(piece.lstrip()) + bound.start(1)
			names.append((bound.group(1), first + bisect_right(starts, where)))
		cursor += len(piece) + 1
	return names


def statementExtents(masked, profile):
	"""[(first, last)] of the import statements of the masked text (the profile's import_line, continued by statementEnd),
	0-based line indexes: all the lines of every statement, whatever it binds."""
	start, lines = re.compile(profile["import_line"]), masked.split("\n")
	out, i = [], 0
	while i < len(lines):
		if not start.search(lines[i]):
			i += 1
			continue
		last = statementEnd(lines, i)
		out.append((i, last))
		i = last + 1
	return out


def statementsOf(masked, profile):
	"""[{"first", "last", "names"}] of the import statements of the masked text (first, last 0-based line indexes); a profile
	without import_names binds no names."""
	lines = masked.split("\n")
	return [{"first": first, "last": last, "names": boundNames(lines, first, last, profile) if importClauses(profile) else []}
		for first, last in statementExtents(masked, profile)]


def importedNames(text, profile):
	"""[(name, line)] every import statement of the text binds, in order."""
	statements = statementsOf(qg_complexity.mask(text, profile), profile)
	return [pair for statement in statements for pair in statement["names"]]


# --- use ----------------------------------------------------------------------------------------------------

def usedWords(text, masked, statements, profile):
	"""The words the file uses: whole words of the masked text outside the import statements and of the replacement
	fields of its strings, plus the names of an export list."""
	lines = masked.split("\n")
	for statement in statements:
		for k in range(statement["first"], statement["last"] + 1):
			lines[k] = ""
	body = "\n".join(lines)
	if profile.get("string_fields"):
		fields = re.compile(profile["string_fields"])
		for start, end in qg_complexity.stringSpans(text, profile):
			body += "\n" + "\n".join(fields.findall(text[start:end]))
	used = set(USE.findall(body))
	if profile.get("export_list"):
		for listing in re.finditer(profile["export_list"], text, re.MULTILINE | re.DOTALL):
			used |= set(WORD.findall(listing.group(1)))
	return used


def isExempt(rawLines, statement, profile):
	marker = profile.get("import_exempt")
	return bool(marker) and bool(re.search(marker, "\n".join(rawLines[statement["first"]:statement["last"] + 1]), re.MULTILINE))


# --- findings -----------------------------------------------------------------------------------------------

def unusedFinding(path, line, name, profile):
	text = f"{path}:{line}: import {name} is never used — remove it"
	comment = profile.get("line_comment")
	if comment:
		text += f', or mark a side-effect import with "{comment} noqa: F401"'
	return {"rule": RULE, "text": text}


def fileFindings(path, text, changed, profile):
	"""One finding per unused name on a changed line of the file's imports."""
	masked = qg_complexity.mask(text, profile)
	statements = statementsOf(masked, profile)
	used = usedWords(text, masked, statements, profile)
	raw = text.split("\n")
	return [unusedFinding(path, line, name, profile)
		for statement in statements if not isExempt(raw, statement, profile)
		for name, line in statement["names"] if line in changed and name not in used]


def stopIfLate():
	left = qg_common.remaining()
	if left is not None and left <= 0:
		raise qg_common.deadlineError(RULE)


def findings(context):
	"""The unused_import findings (and measure findings) of the changed files of every language that has import_names."""
	found = []
	for lang, files in sorted(context["changes"].items()):
		profile = context["langs"].get(lang)
		if not isinstance(profile, dict) or not profile.get("import_names"):
			continue
		for path, changed in sorted(files.items()):
			stopIfLate()
			try:
				found += fileFindings(path, context["texts"][path], changed, profile)
			except Exception as error:  # a changed file the engine can't read is a finding, never a pass
				found.append({"rule": "measure", "text": f"{path}: can't check imports ({str(error)[:200]})"})
	return found
