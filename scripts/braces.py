"""The one rule for braces in text a person or a planning agent wrote and a tool later fills: a verify spec's
strings (scripts/verify_spec.py) and the quality-gates command keys (hooks/lib/qg_common.py). {name} is a
placeholder when name is one the string takes, {{ and }} are one literal brace, and any other brace is a mistake:
a mistyped placeholder, a format conversion ({repo!r}), a JSON snippet, a shell ${VAR}, a brace without its pair.
Such a brace is never guessed to be literal text and never reaches str.format, where it would raise in the middle
of a run: the caller reports it when the text is loaded, with what describe() says of it.
In scripts/ because hooks and sandboxed sessions both use it; standard library only.
"""
import re

# "{{" and "}}" (a literal brace), "{name}" (a placeholder when name is one), and a brace that is neither.
BRACES = re.compile(r"\{\{|\}\}|\{([^{}]*)\}|[{}]")
LITERAL = {"{{": "{", "}}": "}"}
LITERAL_HINT = "write a literal brace as {{ or }}"
# What a report prints of each string: this many characters either side of the brace, and this many braces of
# one string (a script can hold dozens; the first few show the pattern, the count says how many remain).
EXCERPT_CHARS = 30
BRACES_SHOWN = 3


def excerpt(text, start, end):
	"""text around [start, end), cut to EXCERPT_CHARS either side so a long script isn't printed back."""
	low, high = max(0, start - EXCERPT_CHARS), min(len(text), end + EXCERPT_CHARS)
	return ("..." if low else "") + text[low:high] + ("..." if high < len(text) else "")


def badBraces(text, names=None):
	"""One description per brace of text that is neither doubled nor a placeholder of names. names None: every
	{name} counts as one (the caller checks the names itself), so only a brace without its pair is described."""
	return [f"{match.group(0)!r} at character {match.start()} of {excerpt(text, match.start(), match.end())!r}"
		for match in BRACES.finditer(text)
		if match.group(0) not in LITERAL and (match.group(1) is None or (names is not None and match.group(1) not in names))]


def describe(where, bad):
	"""What a report says of one string: where it is and its first BRACES_SHOWN bad braces (badBraces)."""
	more = f" (and {len(bad) - BRACES_SHOWN} more in this string)" if len(bad) > BRACES_SHOWN else ""
	return f"{where}: " + ", ".join(bad[:BRACES_SHOWN]) + more


def placeholders(names):
	"""names as a report lists them: "{a}, {b} and {c}"."""
	names = list(names)
	return " and ".join(filter(None, [", ".join(f"{{{n}}}" for n in names[:-1]), f"{{{names[-1]}}}"]))


def fillBraces(text, mapping):
	"""text with each placeholder of mapping filled and {{ }} made one brace; text must have no bad brace (badBraces)."""
	return BRACES.sub(lambda match: LITERAL[match.group(0)] if match.group(0) in LITERAL else mapping[match.group(1)], text)
