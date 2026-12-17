"""Cyclomatic complexity (CCN) per function: {name, start, end, ccn}, lines 1-based and inclusive.

One counting rule for every engine: CCN = 1 + decision points, where a decision point is
  - if / elif, ternary if, comprehension if               (Python IfExp, comprehension.ifs)
  - for / while loops, comprehension for                  (Go: for, range)
  - except clauses                                        (Python)
  - case clauses of match / switch / select               (Go: default not counted)
  - each boolean operator: and / or, && / ||              (Python BoolOp counts len(values) - 1)
Nested functions and classes are separate entries and don't count toward the enclosing function;
lambdas and Go function literals do. Names are qualified with their enclosing classes and functions
("Class.method", "outer.inner"); Go methods as "Receiver.Name". start is the def / func line
(decorators excluded), matching coverage.py's FN records.

Engines: the gates (the lint-gate own check's rules and crap-gate's CRAP) use the generic engine for every language. Python uses the
standard library `ast` and Go runs qg_goccn.go (go/ast) through `go run`, bounded by the gate's deadline (qg_common.remaining:
running out raises DeadlineReached, never a result), only as the tests' oracles. The generic engine: blank out comments and strings, find
function headers with the profile's regex, take the body by indentation or braces, count the
profile's decision keywords, decision_patterns and boolean operators. Its accuracy is tested against the two parsers.
The profile comes from qg_common.syntaxProfile: a language without one is a named ConfigError (measure), not a KeyError.

Profile keys the generic engine and the mutator read (the one reference; each marked optional is absent = no effect):
  extensions, line_comment, block_comment, strings, raw_strings (no escape), escape, body ("indent" or "brace"),
  function (a regular expression, or a list of them: headerMatch), class, decisions, bool_ops, marker, marker_native,
  bool_swap, negation, literals, delete_with, block_open, params, nesting_blocks, nesting_continue;
  optional, for languages the keys above can't express:
  - multiline_strings: quotes whose strings may span lines (mask: a newline doesn't end them; the escape still works);
  - regex_literal_prev: characters after which a `/` opens a regex literal (mask blanks it up to its closing slash,
    which ignores escaped slashes and slashes inside [...]); a slash with no closing slash on its line is no regex;
  - decision_patterns: regular expressions, each non-overlapping match one decision point (countTokens);
  - uncounted_patterns: regular expressions whose group 1 is blanked in the text countTokens reads, before the decision
    words and patterns run (a guard `if` that a decision pattern already counted with its clause);
  - interpolation: {"open", "close", "prefix"?, "quotes"?}: a string opened by one of `quotes` (any, when absent) and, when
    `prefix` is given, preceded by letters that match it (Python `[fF]`), holds code between `open` and `close` (balanced;
    a doubled one-character `open` is literal text). The CCN text (maskPair) restores that code, strings inside it masked
    again the same way; mask itself blanks the whole string;
  - method_owner: a regular expression whose group 1 is the type of a method's receiver, read from the method's header line (Go):
    the methods of one type are one class for classEntries (WMC); a profile without it has the classes of its `class` key only;
  - decorator: a regular expression for the first line of a decorator: the decorator lines above a function belong to the
    function's enclosing scope, so they are neither the function's own lines nor the nested function's of the enclosing one;
  - comparison_spaced: the mutator changes a comparison operator only with a space on both sides (qg_mutate);
  - type_brace_prev: characters after which a `{` before the body is a type literal, not the body; a `{` inside
    parentheses before the body is one too (braceEnd, BlockScan);
  - type_literal_words: words after which a `{` before the body is a type literal (Go struct and interface: `func f() struct{} {`,
    `func f(x interface{})`), skipped with its `}` like type_brace_prev's (braceEnd, BlockScan);
  - bodyless_end: a character that ends a declaration with no body when met before the body, outside parentheses
    (overload signatures, `declare function`).
A function pattern's group 1 is the name and its match ends after the name: it checks the rest of the header with a
lookahead, because the parameters are read from where the match ends. Patterns run on source written by agents,
outside the sandbox: anchored at the line start, no nested quantifiers.
"""
import ast
import functools
import json
import os
import re
import subprocess
import tempfile

import qg_common

HERE = os.path.dirname(os.path.abspath(__file__))
GO_HELPER = os.path.join(HERE, "qg_goccn.go")


class PythonCounter(ast.NodeVisitor):
	def __init__(self):
		self.count = 1

	def visit_FunctionDef(self, node):
		pass

	visit_AsyncFunctionDef = visit_FunctionDef
	visit_ClassDef = visit_FunctionDef

	def visit_If(self, node):
		self.count += 1
		self.generic_visit(node)

	visit_IfExp = visit_For = visit_AsyncFor = visit_While = visit_ExceptHandler = visit_match_case = visit_If

	def visit_comprehension(self, node):
		self.count += 1 + len(node.ifs)
		self.generic_visit(node)

	def visit_BoolOp(self, node):
		self.count += len(node.values) - 1
		self.generic_visit(node)


def pythonFunctions(text):
	out = []

	def walk(node, prefix):
		for child in ast.iter_child_nodes(node):
			if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
				counter = PythonCounter()
				for statement in child.body:
					counter.visit(statement)
				name = prefix + child.name
				out.append({"name": name, "start": child.lineno, "end": child.end_lineno, "ccn": counter.count})
				walk(child, name + ".")
			elif isinstance(child, ast.ClassDef):
				walk(child, prefix + child.name + ".")
			else:
				walk(child, prefix)

	walk(ast.parse(text), "")
	return out


def goFunctions(texts, goBin):
	"""{path: functions} for several Go sources at once (one `go run`)."""
	if not texts:
		return {}
	with tempfile.TemporaryDirectory() as tmp:
		names = {}
		for i, (path, text) in enumerate(texts.items()):
			name = os.path.join(tmp, f"{i}_{os.path.basename(path)}")
			with open(name, "w", encoding="utf-8") as f:
				f.write(text)
			names[name] = path
		try:
			# nosemgrep: dangerous-subprocess-use-audit — runs the configured Go tool and fixed helper file directly, with no shell.
			result = subprocess.run([goBin, "run", GO_HELPER], input=json.dumps(list(names)), cwd=tmp,
				capture_output=True, text=True, timeout=qg_common.remaining())
		except subprocess.TimeoutExpired:
			raise qg_common.deadlineError("qg_goccn")
		if result.returncode != 0:
			raise RuntimeError(f"qg_goccn failed: {result.stderr.strip()[-500:]}")
		out = {path: [] for path in texts}
		for fn in json.loads(result.stdout):
			out[names[fn.pop("file")]].append(fn)
		return out


def stringEnd(text, start, quote, escape, lineBound):
	"""Index where the string whose contents begin at start ends: its closing quote, the newline when lineBound, the
	end of the text (or past it, after a trailing escape). escape None: no escape character."""
	j, n = start, len(text)
	while j < n and not text.startswith(quote, j):
		if escape and text[j] == escape:
			j += 1
		elif lineBound and text[j] == "\n":
			break
		j += 1
	return j


def opensRegex(out, i, allowed):
	"""Whether a slash at i opens a regex literal: the last non-space character before it in out (comments already
	blanked) is one of allowed, or there is none."""
	k = i - 1
	while k >= 0 and out[k].isspace():
		k -= 1
	return k < 0 or out[k] in allowed


def regexEnd(text, start):
	"""Index just past the closing slash of the regex literal opened at text[start], or -1 when its line holds no
	such slash. A backslash skips the next character (not a newline); a slash inside [...] doesn't close."""
	j, inClass, n = start + 1, False, len(text)
	while j < n and text[j] != "\n":
		char = text[j]
		if char == "\\" and text[j + 1:j + 2] != "\n":
			j += 1
		elif char == "[":
			inClass = True
		elif char == "]":
			inClass = False
		elif char == "/" and not inClass:
			return j + 1
		j += 1
	return -1


def regexLiteral(text, out, i, allowed, noRegex):
	"""(end, noRegex) for the slash at text[i]. A regex literal (opensRegex) that closes on its line is blanked in out
	between its slashes and end is the index past it; otherwise end is 0. A slash that finds no closing slash on its
	line ends regex detection for the rest of that line (noRegex: the index it resumes at), so a line of unclosed
	candidates is scanned once, not once per candidate."""
	if not opensRegex(out, i, allowed):
		return 0, noRegex
	end = regexEnd(text, i)
	if end < 0:
		stop = text.find("\n", i)
		return 0, len(text) if stop < 0 else stop
	out[i + 1:end - 1] = " " * (end - i - 2)
	return end, noRegex


def commentSpan(text, i, profile):
	"""(start, end) of the comment that begins at text[i], or None."""
	line, block = profile.get("line_comment"), profile.get("block_comment")
	n = len(text)
	if line and text.startswith(line, i):
		end = text.find("\n", i)
		return i, n if end < 0 else end
	if block and text.startswith(block[0], i):
		end = text.find(block[1], i + len(block[0]))
		return i, n if end < 0 else end + len(block[1])
	return None


def stringSpan(text, i, quotes, profile):
	"""(content start, content end, end of the literal) of the string that begins at text[i], or None."""
	quote = next((q for q in quotes if text.startswith(q, i)), None)
	if not quote:
		return None
	n, plain, escape = len(text), quote not in set(profile.get("raw_strings") or []), profile.get("escape")
	multiline = quote in set(profile.get("multiline_strings") or [])
	j = stringEnd(text, i + len(quote), quote, escape if plain else None, plain and len(quote) == 1 and not multiline)
	return i + len(quote), min(j, n), min(n, j + len(quote))


def blankSpans(text, profile):
	"""[(start, end, is_string, opening)] of the comment and string contents of the text, in text order; opening is where
	the literal begins (its opening quote; the comment or regex start), start the first character of its content."""
	quotes = sorted(profile.get("strings") or [], key=len, reverse=True)
	regexPrev = profile.get("regex_literal_prev")
	out, spans, i, noRegex = list(text), [], 0, 0

	def add(start, end, isString, opening=None):
		spans.append((start, end, isString, start if opening is None else opening))
		for k in range(start, end):
			if out[k] != "\n":
				out[k] = " "

	while i < len(text):
		comment = commentSpan(text, i, profile)
		if comment:
			add(*comment, False)
			i = comment[1]
			continue
		string = stringSpan(text, i, quotes, profile)
		if string:
			add(string[0], string[1], True, i)
			i = string[2]
			continue
		if regexPrev and text[i] == "/" and i >= noRegex:
			end, noRegex = regexLiteral(text, out, i, regexPrev, noRegex)
			if end:
				spans.append((i + 1, end - 1, False, i))
				i = end
				continue
		i += 1
	return spans


def blanked(text, spans):
	"""text with the content of every span replaced by spaces (newlines kept)."""
	out = list(text)
	for start, end, *_ in spans:
		for k in range(start, end):
			if out[k] != "\n":
				out[k] = " "
	return "".join(out)


def mask(text, profile):
	"""Text with comment and string contents replaced by spaces (newlines kept)."""
	return blanked(text, blankSpans(text, profile))


def stringSpans(text, profile):
	"""[(start, end)] of the string contents mask blanks, in text order (no comment content)."""
	return [(start, end) for start, end, isString, _ in blankSpans(text, profile) if isString]


def interpolates(text, span, profile):
	"""Whether the string of span is one that holds code between the profile's interpolation open and close."""
	rule = profile.get("interpolation")
	start, _, isString, opening = span
	if not rule or not isString:
		return False
	if rule.get("quotes") and text[opening:start] not in rule["quotes"]:
		return False
	if not rule.get("prefix"):
		return True
	letters = re.search(r"[A-Za-z]{0,2}$", text[max(0, opening - 2):opening]).group()
	return re.search(rule["prefix"], letters) is not None


class FieldScan:
	"""The replacement fields of a string's content, read one step at a time: the text between the profile's interpolation
	`open` and `close` (balanced braces; strings inside a field are skipped as strings; a doubled one-character `open`
	outside a field is literal). A field that never closes is not one."""

	def __init__(self, content, profile):
		rule = profile["interpolation"]
		self.content, self.profile = content, profile
		self.opener, self.closer, self.brace = rule["open"], rule["close"], rule["open"][-1]
		self.quotes = sorted(profile.get("strings") or [], key=len, reverse=True)
		self.fields, self.depth, self.first = [], 0, 0

	def run(self):
		i = 0
		while i < len(self.content):
			i = self.outside(i) if self.depth == 0 else self.inside(i)
		return self.fields

	def outside(self, i):
		"""The index after what stands at i outside a field."""
		if len(self.opener) == 1 and self.content.startswith(self.opener * 2, i):
			return i + 2
		if self.content.startswith(self.opener, i):
			self.depth, self.first = 1, i + len(self.opener)
			return self.first
		return i + 1

	def inside(self, i):
		"""The index after what stands at i inside a field."""
		string = stringSpan(self.content, i, self.quotes, self.profile)
		if string:
			return string[2]
		if self.content[i] == self.brace:
			self.depth += 1
		elif self.content.startswith(self.closer, i):
			self.depth -= 1
			if self.depth == 0:
				self.fields.append((self.first, i))
			return i + len(self.closer)
		return i + 1


def fieldSpans(content, profile):
	"""[(start, end)] of the outermost replacement fields of a string's content (FieldScan)."""
	return FieldScan(content, profile).run()


def printable(text):
	"""text with every character that splitlines would take for a line break, other than a newline, replaced by a space (the
	lines of the counting text must be those of the mask)."""
	return "".join(c if c in "\n\t" or c.isprintable() else " " for c in text)


def countingText(text, profile, spans=None):
	"""The text CCN is counted on: mask(text), with the code of the interpolating strings' replacement fields restored
	(strings inside a field masked again, the same way). As long as mask's, over the same lines. A profile without
	`interpolation` gets mask's text."""
	spans = blankSpans(text, profile) if spans is None else spans
	out = list(blanked(text, spans))
	if not profile.get("interpolation"):
		return "".join(out)
	for span in spans:
		if not interpolates(text, span, profile):
			continue
		content = text[span[0]:span[1]]
		for a, b in fieldSpans(content, profile):
			out[span[0] + a:span[0] + b] = printable(countingText(content[a:b], profile))
	return "".join(out)


def maskPair(text, profile):
	"""(mask(text, profile), countingText(text, profile)) from one scan of the text."""
	spans = blankSpans(text, profile)
	return blanked(text, spans), countingText(text, profile, spans)


def indentOf(line):
	return len(line) - len(line.lstrip())


def bracketDelta(line):
	return sum(line.count(c) for c in "([{") - sum(line.count(c) for c in ")]}")


def indentEnd(lines, start):
	"""Last line (0-based) of the indented block whose header starts at lines[start]."""
	base, depth, i = indentOf(lines[start]), 0, start
	while True:
		depth += bracketDelta(lines[i])
		if depth <= 0 or i + 1 >= len(lines):
			break
		i += 1
	end = i
	for j in range(i + 1, len(lines)):
		if not lines[j].strip():
			continue
		if indentOf(lines[j]) <= base and depth <= 0:
			break
		depth += bracketDelta(lines[j])
		end = j
	return end


class BlockScan:
	"""A brace block read one character at a time from its header on (braceEnd with type_brace_prev or bodyless_end).
	Before the body opens, a `{` inside parentheses, or after one of the profile's type_brace_prev characters, is a
	type or default literal (skipped with its `}`), not the body; the profile's bodyless_end character outside
	parentheses ends a declaration that has no body."""

	def __init__(self, profile):
		self.typePrev = profile.get("type_brace_prev") or ""
		self.typeWords = set(profile.get("type_literal_words") or [])
		self.bodyless = profile.get("bodyless_end")
		self.depth = self.parens = self.skipping = 0
		self.before, self.opened = "", False
		self.word = self.lastWord = ""

	def feed(self, char):
		"""Whether the block ends at char."""
		ended = self.step(char)
		if char.isalnum() or char == "_":
			self.word += char
		elif char.isspace():
			self.word, self.lastWord = "", self.word or self.lastWord
		else:
			self.word = self.lastWord = ""
		if not char.isspace():
			self.before = char
		return ended

	def step(self, char):
		if self.skipping:
			self.skipping += (char == "{") - (char == "}")
		elif char == "{":
			self.openBrace()
		elif char == "}":
			self.depth -= 1
			return self.opened and self.depth == 0
		elif char in "()":
			self.parens = max(0, self.parens + (char == "(") - (char == ")"))
		elif char == self.bodyless:
			return not self.opened and self.parens == 0
		return False

	def openBrace(self):
		literal = self.parens > 0 or (self.before != "" and self.before in self.typePrev) \
			or (self.word or self.lastWord) in self.typeWords
		if not self.opened and literal:
			self.skipping = 1
		else:
			self.depth += 1
			self.opened = True


def headerBraceEnd(lines, start, profile):
	"""braceEnd for a profile with type_brace_prev or bodyless_end: the header is read first (BlockScan)."""
	scan = BlockScan(profile)
	for i in range(start, len(lines)):
		if any(scan.feed(char) for char in lines[i]):
			return i
	return len(lines) - 1


HEADER_KEYS = ("type_brace_prev", "bodyless_end", "type_literal_words")


def braceEnd(lines, start, profile=None):
	"""Last line (0-based) of the brace block whose header starts at lines[start]: the line of the `}` that closes the
	first `{`; with the profile's type_brace_prev or bodyless_end, the first `{` that is the body (headerBraceEnd)."""
	if profile and any(profile.get(key) for key in HEADER_KEYS):
		return headerBraceEnd(lines, start, profile)
	depth, opened = 0, False
	for i in range(start, len(lines)):
		for char in lines[i]:
			if char == "{":
				depth += 1
				opened = True
			elif char == "}":
				depth -= 1
				if opened and depth == 0:
					return i
	return len(lines) - 1


def blankGroup(match):
	"""The matched text with its group 1 replaced by spaces."""
	text, (start, end) = match.group(0), (match.start(1) - match.start(), match.end(1) - match.start())
	return text[:start] + " " * (end - start) + text[end:]


def withoutUncounted(text, profile):
	"""text with group 1 of every uncounted_patterns match blanked."""
	for pattern in profile.get("uncounted_patterns") or []:
		text = re.sub(pattern, blankGroup, text)
	return text


def countTokens(text, profile):
	text, count = withoutUncounted(text, profile), 0
	for word in profile.get("decisions") or []:
		count += len(re.findall(rf"\b{re.escape(word)}\b", text))
	for op in profile.get("bool_ops") or []:
		pattern = rf"\b{re.escape(op)}\b" if op.isalpha() else re.escape(op)
		count += len(re.findall(pattern, text))
	for pattern in profile.get("decision_patterns") or []:
		count += sum(1 for _ in re.finditer(pattern, text))
	return count


def headerMatch(profile, line):
	"""The match of a function header on line, or None: the profile's `function` is one regular expression or a list of
	them, the first that matches wins, and its group 1 is the name. A pattern's match ends after the name (a pattern
	looks at the rest of the header through a lookahead), where the parameters begin. The one
	definition of a function header: scanBlocks uses it."""
	patterns = profile["function"]
	for pattern in [patterns] if isinstance(patterns, str) else patterns:
		if (match := re.match(pattern, line)):
			return match
	return None


def decoratorStarts(lines, profile):
	"""{last line: first line} of every decorator statement (0-based); empty without the profile's `decorator`. A decorator
	runs to where its brackets close."""
	if not profile.get("decorator"):
		return {}
	decorator, out = re.compile(profile["decorator"]), {}
	for i, line in enumerate(lines):
		if decorator.match(line):
			end, depth = i, bracketDelta(line)
			while depth > 0 and end + 1 < len(lines):
				end += 1
				depth += bracketDelta(lines[end])
			out[end] = i
	return out


def headOf(lines, i, starts):
	"""First line of the decorators above the header at lines[i] (blank lines between are skipped), i without any."""
	head, k = i, i - 1
	while k >= 0:
		if not lines[k].strip():
			k -= 1
		elif k in starts:
			head = k = starts[k]
			k -= 1
		else:
			break
	return head


def scanBlocks(lines, profile):
	"""Every function and class header of the masked lines with its span: {kind, name, start, end}, 0-based."""
	classRe = re.compile(profile["class"]) if profile.get("class") else None
	endOf = indentEnd if profile.get("body") == "indent" else functools.partial(braceEnd, profile=profile)
	blocks = []
	for i, line in enumerate(lines):
		if (match := headerMatch(profile, line)):
			blocks.append({"kind": "function", "name": match.group(1), "start": i, "end": endOf(lines, i)})
		elif classRe and (match := classRe.match(line)):
			blocks.append({"kind": "class", "name": match.group(1), "start": i, "end": endOf(lines, i)})
	return blocks


def contains(outer, inner):
	return outer is not inner and outer["start"] < inner["start"] <= outer["end"]


def qualified(block, blocks):
	"""(qualified name, the blocks around it from the outermost in): the name carries the enclosing classes and functions."""
	outer = sorted((b for b in blocks if contains(b, block)), key=lambda b: b["start"])
	return ".".join([b["name"] for b in outer] + [block["name"]]), outer


def blockEntry(block, blocks, lines, heads):
	inner = [b for b in blocks if contains(block, b)]
	ownAt = [k for k in range(block["start"], block["end"] + 1) if not any(heads[id(b)] <= k <= b["end"] for b in inner)]
	name, outer = qualified(block, blocks)
	owner = ".".join(b["name"] for b in outer) if outer and outer[-1]["kind"] == "class" else None
	return {"name": name, "start": block["start"] + 1, "end": block["end"] + 1, "own": [lines[k] for k in ownAt],
		"own_at": ownAt, "owner": owner}


def functionBlocks(lines, profile):
	"""The functions of masked source lines: {name, start, end, own, own_at, owner}, start and end 1-based and inclusive, owner the qualified name of the class the function stands directly in (None when it stands in a function or nowhere), own the
	function's lines without those of the functions and classes nested in it (and without a nested function's decorators),
	own_at their 0-based indexes (the lines of the CCN text, countingText, that CCN is counted on). Names are qualified with the enclosing
	classes and functions. The one place that finds function spans: CCN (genericFunctions) reads them."""
	blocks, starts = scanBlocks(lines, profile), decoratorStarts(lines, profile)
	heads = {id(b): headOf(lines, b["start"], starts) if b["kind"] == "function" else b["start"] for b in blocks}
	return [blockEntry(b, blocks, lines, heads) for b in blocks if b["kind"] == "function"]


def classEntries(lines, counting, profile):
	"""[{name, start, end, wmc}] of every class of the masked lines: the profile's `class` blocks, names qualified, and (Go) one
	class per receiver type the profile's `method_owner` reads from the method headers. wmc is the sum of the CCN of the
	functions that stand directly in the class (a function nested in a method, or in a nested class, is not one of them); a
	class with no function has 0."""
	blocks, functions = scanBlocks(lines, profile), functionBlocks(lines, profile)
	wmc = {}
	for fn in functions:
		if fn["owner"] is not None:
			wmc[fn["owner"]] = wmc.get(fn["owner"], 0) + blockCcn(fn, counting, profile)
	out = [{"name": (name := qualified(b, blocks)[0]), "start": b["start"] + 1, "end": b["end"] + 1, "wmc": wmc.get(name, 0)}
		for b in blocks if b["kind"] == "class"]
	return out + methodOwners(functions, lines, counting, profile)


def methodOwners(functions, lines, counting, profile):
	"""One class per receiver type for a profile with `method_owner` (a regular expression whose group 1 is the type of the
	receiver, read from the header line of a method): spans from the first to the last method, wmc their CCN sum."""
	if not profile.get("method_owner"):
		return []
	pattern, owners = re.compile(profile["method_owner"]), {}
	for fn in functions:
		if (match := pattern.match(lines[fn["start"] - 1])):
			owner = owners.setdefault(match.group(1), {"name": match.group(1), "start": fn["start"], "end": fn["end"], "wmc": 0})
			owner["start"], owner["end"] = min(owner["start"], fn["start"]), max(owner["end"], fn["end"])
			owner["wmc"] += blockCcn(fn, counting, profile)
	return list(owners.values())


def blockCcn(block, counting, profile):
	"""CCN of a functionBlocks entry: 1 + the decision points of its own lines in counting (the lines of countingText)."""
	return 1 + countTokens("\n".join(counting[k] for k in block["own_at"]), profile)


def genericFunctions(text, profile):
	masked, counting = maskPair(text, profile)
	counting = counting.splitlines()
	return [{"name": b["name"], "start": b["start"], "end": b["end"], "ccn": blockCcn(b, counting, profile)}
		for b in functionBlocks(masked.splitlines(), profile)]


def markedLines(text, profile):
	"""Lines an exclusion marker covers (1-based). Empty when the coverage tool applies its own (marker_native)."""
	if not profile.get("marker") or profile.get("marker_native"):
		return set()
	marker = re.compile(profile["marker"])
	lines = text.splitlines()
	masked = mask(text, {**profile, "line_comment": None}).splitlines()
	out = set()
	for i, line in enumerate(lines):
		if marker.search(line):
			code = masked[i].split(profile["line_comment"])[0].rstrip() if profile.get("line_comment") else masked[i]
			end = braceEnd(lines, i, profile) if code.endswith("{") else i
			out.update(range(i + 1, end + 2))
	return out


def measure(lang, texts, langs):
	"""{path: functions} for {path: source text} of one language: the generic engine for every language (Python's `ast` and Go's
	go/ast, pythonFunctions and goFunctions, are the tests' oracles; their parity is tested)."""
	profile = qg_common.syntaxProfile(langs, lang)
	return {path: genericFunctions(text, profile) for path, text in texts.items()}
