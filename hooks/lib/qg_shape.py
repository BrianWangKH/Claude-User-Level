"""Shape metrics of functions and the diff-only ratchet over them (gates/static-gate.py).

One engine for every language: the generic one of qg_complexity (qg_langs.json profiles). A function's
  - lines   = end - start + 1 on the span qg_complexity.functionBlocks finds (nested functions, comments and
              blanks included; start is the def / func line);
  - params  = top-level comma items of the first parenthesis group after the function name, minus the receiver
              (a first item named in the profile's params.receiver_names); Go counts every item;
  - nesting = most control blocks around a statement of the function's own lines (nested functions excluded;
              the function body is level 0). nesting_blocks open a level; nesting_continue (elif, else, except,
              finally, case, Go else) take their predecessor's level and add none;
  - ccn     = qg_complexity.blockCcn: countTokens over the same own lines of the CCN text (one counting rule per metric).
FUNCTION_RULES (per function: lines, parameters, nesting, CCN) and DIFF_RULES (per diff) are the rule tables the gate loops over: adding
an entry changes nothing else in the gate. A finding is {"rule": <id>, "text": <message line>}. The DIFF_RULES
entries are duplicateRule (qg_dup: a block a change adds that is repeated elsewhere; its limits are dup_window_lines,
dup_common_pct and dup_common_min_files_count, checked by checkLimits) and unusedImportRule (qg_imports: an import a
change adds that the file never uses; no limits).
"""
import os
import re

import homepath  # noqa: F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig
import qg_common
import qg_complexity
import qg_dup
import qg_imports

STYLE_GO = "go"
BARE_MARKERS = ("*", "/")
WORD = re.compile(r"\w+")
OPEN_BRACKETS, CLOSE_BRACKETS = "([{", ")]}"
# A Go line that ends in one of these continues on the next line (no statement end yet); `++` and `--` end one.
CONTINUES = tuple(",&|+-*/(=<>!.")
STATEMENT_ENDS = ("++", "--")

FUNCTION_RULES = (
	{"id": "function_lines", "label": "function lines", "limit_key": "function_lines_max", "measure": lambda fn: fn["lines"]},
	{"id": "params", "label": "parameters", "limit_key": "params_max", "measure": lambda fn: fn["params"]},
	{"id": "nesting", "label": "nesting depth", "limit_key": "nesting_max", "measure": lambda fn: fn["nesting"]},
	{"id": "ccn", "label": "CCN", "limit_key": "ccn_max", "measure": lambda fn: fn["ccn"]},
)
# The rules over a class (qg_complexity.classEntries): WMC, the sum of the CCN of its direct functions. Same ratchet, so a split
# of a method into several methods of one class cannot lower it (the sum stays, up to +1 per new method).
CLASS_RULES = (
	{"id": "wmc", "label": "WMC", "limit_key": "wmc_max", "measure": lambda c: c["wmc"], "noun": "class", "advice": "split the class"},
)
# Every rule id the gate can emit and what to do about it (static-gate's refusal prints one line per id present, rule
# order = this order). function_lines, params, nesting, ccn come from FUNCTION_RULES and wmc from CLASS_RULES; the diff rules (DIFF_RULES entries are
# functions without an id attribute, so their ids can't be listed from the table) must register theirs here, and
# their test says so. An id missing here gets static-gate.GENERIC_HINT, never a failure.
SHAPE_HINT = "Split the function (extract a helper), take fewer parameters or flatten the nesting; none of this needs a test."
RULE_HINTS = {
	"function_lines": SHAPE_HINT,
	"params": SHAPE_HINT,
	"nesting": SHAPE_HINT,
	"ccn": "Split the function: move a branch or a loop into a helper; none of this needs a test.",
	"wmc": "Move a group of methods into a class of their own (a collaborator); don't split a method to move complexity around.",
	"duplicate_block": "Move the copied block into one shared function, or put a `" + qg_dup.MARKER_TAG + " <reason>` marker above "
		"each copy when the copy is on purpose.",
	"dup_marker": "Give every " + qg_dup.MARKER_TAG + " marker a reason, and keep their number within the limit.",
	"unused_import": "Remove the import, or use the name.",
	"measure": "The file can't be measured; report it, don't change the code for this.",
}
DUP_LIMITS = (("dup_window_lines", 2, None), ("dup_common_pct", 1, 100), ("dup_common_min_files_count", 1, None))


def languageOf(path, langs):
	"""The profile name of langs whose "extensions" hold the path's extension, or None."""
	ext = os.path.splitext(path)[1]
	for name, profile in langs.items():
		if isinstance(profile, dict) and ext in profile.get("extensions", []):
			return name
	return None


def duplicateRule(context):
	"""The DIFF_RULES entry of the duplicate-block rule (qg_dup passes languageOf back: it cannot import this module)."""
	return qg_dup.findings(context, languageOf)


def unusedImportRule(context):
	"""The DIFF_RULES entry of the unused-import rule (qg_imports: an import a change adds that the file never uses)."""
	return qg_imports.findings(context)


DIFF_RULES = (duplicateRule, unusedImportRule)


# --- parameters ---------------------------------------------------------------------------------------

def headerChars(lines, start, offset):
	"""The characters of the header from lines[start][offset:] onward (the text after the function name)."""
	yield from lines[start][offset:] + "\n"
	for line in lines[start + 1:]:
		yield from line + "\n"


def headerItems(lines, start, profile):
	"""The comma-separated items inside the first parenthesis group after the function name, stripped, empty ones
	(a trailing comma) left out. Brackets before the group (Go type parameters) are skipped."""
	match = qg_complexity.headerMatch(profile, lines[start])
	items, item, depth, square = [], [], 0, 0
	for char in headerChars(lines, start, match.end()):
		if depth == 0:
			square += (char == "[") - (char == "]")
			depth = 1 if char == "(" and square == 0 else 0
			continue
		depth += (char in OPEN_BRACKETS) - (char in CLOSE_BRACKETS)
		if depth == 0:
			break
		if depth == 1 and char == ",":
			items.append("".join(item))
			item = []
		else:
			item.append(char)
	return [part.strip() for part in items + ["".join(item)] if part.strip()]


def paramCount(items, params):
	"""Parameters in the header items: Go every item; named style without the bare * and / markers and without a
	leading receiver."""
	if params["style"] == STYLE_GO:
		return len(items)
	names = [item for item in items if item not in BARE_MARKERS]
	first = WORD.match(names[0]) if names else None
	return len(names) - (1 if first and first.group() in params["receiver_names"] else 0)


# --- nesting ------------------------------------------------------------------------------------------

def firstWord(text):
	match = WORD.match(text.lstrip())
	return match.group() if match else ""


def statements(lines):
	"""[(indent, text)] of the logical statements of lines: a line inside brackets or after a backslash belongs to
	the statement it continues."""
	out, depth, continued = [], 0, False
	for line in lines:
		if not line.strip():
			continue
		if depth <= 0 and not continued:
			out.append([qg_complexity.indentOf(line), line.strip()])
		else:
			out[-1][1] += " " + line.strip()
		depth += qg_complexity.bracketDelta(line)
		continued = line.rstrip().endswith("\\")
	return out


def hasTopColon(text):
	depth = 0
	for char in text:
		depth += (char in OPEN_BRACKETS) - (char in CLOSE_BRACKETS)
		if char == ":" and depth == 0:
			return True
	return False


def keywordOf(text, profile):
	"""(word, is the statement a block head): the first word after an async, and a block head has a colon outside
	brackets (so `match = 1` is no block)."""
	word = firstWord(text)
	if word == "async":
		word = firstWord(text.lstrip()[len("async"):])
	return word, hasTopColon(text)


def closeBlocks(stack, indent):
	"""Pops the open blocks a statement at indent ends; the one that stood at the same indent (its sibling) or None."""
	sibling = None
	while stack and stack[-1][0] >= indent:
		popped = stack.pop()
		if popped[0] == indent:
			sibling = popped
	return sibling


def indentNesting(lines, profile):
	"""Nesting of an indentation-block language: a stack of (indent, opens a level) of the open block heads. A
	continuation (elif, else, case ...) opens a level only when the sibling it replaces did."""
	blocks, continues = set(profile["nesting_blocks"]), set(profile["nesting_continue"])
	stack, best = [], 0
	for indent, text in statements(lines):
		word, isHead = keywordOf(text, profile)
		sibling = closeBlocks(stack, indent)
		if not isHead or word not in blocks | continues:
			continue
		stack.append((indent, word in blocks or (sibling is not None and sibling[1])))
		best = max(best, sum(1 for entry in stack if entry[1]))
	return best


def lineContinues(line):
	text = line.rstrip()
	return text.endswith(CONTINUES) and not text.endswith(STATEMENT_ENDS)


def braceLevel(statement, lastClosed, profile):
	"""Whether the `{` after this statement opens a level."""
	word = firstWord(statement)
	return word in profile["nesting_blocks"] or (word in profile["nesting_continue"] and lastClosed)


def braceNesting(lines, profile):
	"""Nesting of a brace language: a `{` opens a level when its statement starts with a nesting block word, repeats
	the level of the `}` just closed after an else, and is no level otherwise (function bodies and literals,
	composite values). The parenthesis count restarts inside a brace, so a function literal passed as an argument
	has statements of its own."""
	stack, levels, best, statement, lastClosed, parens = [], 0, 0, "", False, 0
	for line in lines:
		for char in line:
			if char == "{":
				isLevel = braceLevel(statement, lastClosed, profile)
				stack.append((isLevel, parens))
				parens, statement, levels = 0, "", levels + isLevel
				best = max(best, levels)
			elif char == "}":
				lastClosed, parens = stack.pop() if stack else (False, 0)
				levels, statement = levels - lastClosed, ""
			else:
				parens += (char == "(") - (char == ")")
				statement += char
		if parens <= 0 and not lineContinues(line):
			statement = ""
	return best


def nestingOf(own, profile):
	return indentNesting(own, profile) if profile.get("body") == "indent" else braceNesting(own, profile)


# --- shapes ---------------------------------------------------------------------------------------------

def functionShapes(text, profile):
	"""[{name, start, end, lines, params, nesting, ccn}] of every function of text, in source order; name, start,
	end and ccn are those of qg_complexity.genericFunctions."""
	masked, counting = qg_complexity.maskPair(text, profile)
	lines, counting = masked.splitlines(), counting.splitlines()
	out = []
	for block in qg_complexity.functionBlocks(lines, profile):
		items = headerItems(lines, block["start"] - 1, profile)
		out.append({"name": block["name"], "start": block["start"], "end": block["end"],
			"lines": block["end"] - block["start"] + 1, "params": paramCount(items, profile["params"]),
			"nesting": nestingOf(block["own"], profile),
			"ccn": qg_complexity.blockCcn(block, counting, profile)})
	return out


def classShapes(text, profile):
	"""[{name, start, end, wmc}] of every class of text (qg_complexity.classEntries over the same CCN text as functionShapes)."""
	masked, counting = qg_complexity.maskPair(text, profile)
	return qg_complexity.classEntries(masked.splitlines(), counting.splitlines(), profile)


# --- limits and the ratchet ------------------------------------------------------------------------------

def checkLimits(limits):
	"""ConfigError unless every limit a rule names is a positive integer (the duplicate rule's three: an integer in its
	range): a value that isn't one must never end as "no limit"."""
	for rule in FUNCTION_RULES + CLASS_RULES:
		value = limits.get(rule["limit_key"])
		if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
			raise homeconfig.ConfigError(f"limit {rule['limit_key']} must be a positive integer, got {value!r} "
				f"({homeconfig.where('quality')}, or \"limits\" in {qg_common.CONFIG_FILE})")
	for key, low, high in DUP_LIMITS:
		value = limits.get(key)
		if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
			raise homeconfig.ConfigError(f"limit {key} must be an integer from {low}{'' if high is None else f' to {high}'}, "
				f"got {value!r} ({homeconfig.where('quality')}, or \"limits\" in {qg_common.CONFIG_FILE})")


def ruleFinding(rule, fn, old, path, limits):
	"""The finding text of one rule for one changed function or class, or None. Over the limit on the base: it may not grow."""
	value, limit = rule["measure"](fn), limits[rule["limit_key"]]
	was = rule["measure"](old) if old is not None else None
	where = f"{fn['name']} ({path}:{fn['start']})"
	noun = rule.get("noun", "function")
	if was is not None and was > limit:
		if value > was:
			return f"{where}: {rule['label']} {value}, was {was} on the base; an over-limit {noun} must not grow"
		return None
	if value > limit:
		return f"{where}: {rule['label']} {value} > {limit}; {rule.get('advice', 'split it')}"
	return None


def functionFindings(path, shapes, olds, changed, limits):
	"""Findings for the functions of path that a changed line touches (the ratchet: a new function meets every
	limit, one already over a limit on the base may not grow on that metric)."""
	baseByName = {fn["name"]: fn for fn in olds}
	out = []
	for fn in shapes:
		if not any(fn["start"] <= n <= fn["end"] for n in changed):
			continue
		for rule in FUNCTION_RULES:
			text = ruleFinding(rule, fn, baseByName.get(fn["name"]), path, limits)
			if text:
				out.append({"rule": rule["id"], "text": text})
	return out


def classFindings(path, classes, olds, changed, limits):
	"""Findings for the classes of path that a changed line touches (the same ratchet as functionFindings, by qualified name)."""
	baseByName = {c["name"]: c for c in olds}
	out = []
	for c in classes:
		if not any(c["start"] <= n <= c["end"] for n in changed):
			continue
		for rule in CLASS_RULES:
			text = ruleFinding(rule, c, baseByName.get(c["name"]), path, limits)
			if text:
				out.append({"rule": rule["id"], "text": text})
	return out


def baseShapes(text, profile):
	"""The function and class shapes of the base text; ([], []) when there is none or it can't be measured (everything is then
	new)."""
	if text is None:
		return [], []
	try:
		return functionShapes(text, profile), classShapes(text, profile)
	except Exception:  # a base the engine can't read gives no counterpart; the current text is judged on its own
		return [], []


def fileFindings(path, text, base, changed, profile, limits):
	"""(findings, wmc, class wmc) of one changed file: wmc is the sum of CCN of all its functions, class wmc {class: its WMC}; both
	None when it can't be measured (a finding then says so)."""
	try:
		shapes, classes = functionShapes(text, profile), classShapes(text, profile)
	except Exception as error:  # the engine's failure is a finding, never a silent pass
		return [{"rule": "measure", "text": f"{path}: can't measure ({str(error)[:200]})"}], None, None
	oldShapes, oldClasses = baseShapes(base, profile)
	findings = functionFindings(path, shapes, oldShapes, changed, limits) + classFindings(path, classes, oldClasses, changed, limits)
	return findings, sum(fn["ccn"] for fn in shapes), {c["name"]: c["wmc"] for c in classes}
