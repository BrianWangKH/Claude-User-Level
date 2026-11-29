"""SessionStart(*) [main session]: the decision-principle checklists are in the main session's context from the start.

The main session (interactive, or a headless worker's orchestrator under claude -p) gets them only through skill
route, which the model has to remember to load, and they can drop out after a compaction; frontmatter `skills:`
preloads only into subagents, never into a main session started with --agent. Registered with no matcher, this
runs on startup, resume, clear and compact, and adds the full SKILL.md of every skill in home.json hooks
session_start_principle_skills, each under a header naming it. A subagent (an input with agent_id) gets nothing:
it preloads its own branches through frontmatter.

Fail visible, never a silent wrong result:
- A skill file that can't be read: a line naming it comes first, then whatever did load.
- Text above hooks session_start_context_max_chars (Claude Code keeps only a preview of a larger hook output):
  a warning line naming the limit and the files comes first, so it survives the preview; nothing is cut here.
Either warning also reaches the person (systemMessage, joined by hook-entry.py) and stderr; the model sees it in
the context.

Reads: the hook input (agent_id), home.json hooks session_start_principle_skills and
session_start_context_max_chars, skills/<name>/SKILL.md of this tree.
Writes: nothing.
Output: check(data) returns the SessionStart context (with a systemMessage when it holds a warning), or None for
a subagent.
Fails: open — SessionStart must never break the session; an unreadable file is a line in the context, and any
other error makes hook-entry.py warn the person once and record a hook-failed event.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import hookio  # noqa: E402

NAME = "principles-context"
EVENT = "SessionStart"
SKILLS_KEY = "session_start_principle_skills"
LIMIT_KEY = "session_start_context_max_chars"
SKILL_FILE = "SKILL.md"


def skillsDir():
	"""This tree's skills/ (tests replace it)."""
	return os.path.join(homepath.HOME_ROOT, "skills")


def relPath(name):
	return f"skills/{name}/{SKILL_FILE}"


def loadSkills(names):
	"""([(name, text)] of the files that loaded, [line] for each that didn't)."""
	loaded, problems = [], []
	for name in names:
		try:
			with open(os.path.join(skillsDir(), name, SKILL_FILE), encoding="utf-8") as f:
				loaded.append((name, f.read()))
		except (OSError, UnicodeDecodeError) as error:
			problems.append(f"{NAME}: WARNING: principle file {relPath(name)} could not be loaded "
				f"({hookio.errorText(error)}); its checklists are missing from this context: load skill {name} by hand.")
	return loaded, problems


def section(name, text):
	return f"===== skill {name} ({relPath(name)}) =====\n{text.rstrip()}\n"


def overLimit(length, limit, names):
	return (f"{NAME}: WARNING: the principle text is {length} characters, above the limit of {limit} "
		f"(hooks {LIMIT_KEY}); Claude Code may keep only a preview of it. Files: "
		+ ", ".join(relPath(n) for n in names) + ". Nothing was cut here: load the skills by hand if the text below ends early.")


def check(data):
	if data.get("agent_id"):
		return None
	names = hookio.setting(SKILLS_KEY)
	limit = hookio.setting(LIMIT_KEY)
	loaded, problems = loadSkills(names)
	body = "\n".join(section(name, text) for name, text in loaded)
	head = list(problems)
	text = "\n".join(head + [body])
	if len(text) > limit:
		head.insert(0, overLimit(len(text), limit, names))
		text = "\n".join(head + [body])
	output = hookio.context(EVENT, text)
	if head:
		for line in head:
			print(line, file=sys.stderr)
		output.update(hookio.warnUser("\n".join(head)))
	return output
