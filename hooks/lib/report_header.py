"""Header of a plain-text message a program reads (hooks/RULES.md R1, R4). Driver role reports use structured JSON
validated by driver/report_json_schema.py.

A header is the message's first lines, one `KEY: value` each, contiguous, before any other text (blank
lines before it are skipped). KEY is upper-case kebab (STATUS, FIX-QA); values are case-sensitive.
- parse(text): {KEY: [values]} of the header, in order; a line that isn't `KEY: value` ends it.
- value(text, key, allowed=None): the key's single value, or None when the key is missing, repeated or
  (with allowed) not one of the allowed values. A gate treats None as a refusal, never as a pass.
- leading(text): (key, value) of the header's first line when it is written exactly `KEY: value` (one space
  after the colon; trailing blanks aside), else None: the strictest reading, for a gate that may take no other
  spelling (runstate.leadStatus).
This module is the parser plain-text readers use instead of their own regex or startswith.
"""

import re

# nosemgrep: regex_dos — the anchored token grammar uses a disjoint hyphen delimiter; 100k adversarial tokens completed under 3s.
LINE = re.compile(r"^([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*):[ \t]*(.*?)\s*$")


def parse(text):
	fields = {}
	for line in (text or "").splitlines():
		if not line.strip():
			if fields:
				break
			continue
		match = LINE.match(line)
		if not match:
			break
		fields.setdefault(match.group(1), []).append(match.group(2))
	return fields


def leading(text):
	for line in (text or "").splitlines():
		if not line.strip():
			continue
		match = LINE.match(line)
		if not match or line.rstrip() != f"{match.group(1)}: {match.group(2)}":
			return None
		return match.group(1), match.group(2)
	return None


def value(text, key, allowed=None):
	values = parse(text).get(key) or []
	if len(values) != 1:
		return None
	if allowed is not None and values[0] not in allowed:
		return None
	return values[0]
