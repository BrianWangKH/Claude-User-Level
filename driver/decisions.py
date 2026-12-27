"""The answers a person can give to a stop, as pure functions over the stop and the answer text.

A stop caused by a gate error takes three answers: retry (run the stopped gates again), repair qa [note] and repair dev
[note] (that role repairs it, with the stop's reason and the note in its prompt, and every gate after it runs again). A hot
fix has one worker that owns tests and implementation, so its stops take retry and repair worker [note]. Every other stop
takes free text (no choices). An answer outside the choices is refused with the valid ones named; whoever waits keeps waiting.
"""

from typing import NamedTuple

from driver import config

RETRY = "retry"
REPAIR = "repair"
QA, DEV, WORKER = "qa", "dev", "worker"
GATES = "_gates"  # the suffix of the steps that run gates (implementation.py, hot_fix.py)
CHANGED_AFTER_GATES = "checkout changed after validation"
GATES_OF_COMMIT = {"commit_tests": "qa_gates", "commit_impl": "dev_gates"}


class Answer(NamedTuple):
	action: str  # RETRY or REPAIR
	role: str  # QA, DEV or WORKER; "" for a retry
	note: str  # as the person wrote it: quotes, newlines and leading dashes included


def choicesFor(hot):
	"""The answers a gate error takes. hot: the run is a hot fix (one worker, no qa or developer)."""
	return (RETRY, *(f"{REPAIR} {role}" for role in ((WORKER,) if hot else (QA, DEV))))


def gateStepOf(stop, scope):
	"""The gate step an implementation stop goes on at, or "" when it is no gate stop. Files that changed between the gates
	and the commit need the gates again: returning to the commit would only find the same difference."""
	step = stop.get("resume_node", "")
	if stop.get("reason") == CHANGED_AFTER_GATES and step in GATES_OF_COMMIT:
		return "worker_gates" if scope == "hot" else GATES_OF_COMMIT[step]
	return step if step.endswith(GATES) else ""


def parse(text, choices):
	"""The Answer in text, or None when it is none of choices. The words are read without case; a retry takes no note, since
	no role would read it."""
	if not isinstance(text, str):
		return None
	words = text.split(None, 2)
	action = words[0].lower() if words else ""
	if action == RETRY and len(words) == 1:
		return Answer(RETRY, "", "")
	role = words[1].lower() if len(words) > 1 else ""
	if action == REPAIR and f"{REPAIR} {role}" in choices:
		return Answer(REPAIR, role, words[2].rstrip() if len(words) > 2 else "")
	return None


def refusalOf(text, choices):
	"""Why text is no answer to a stop with these choices, naming the valid ones; "" when it is one, or when the stop takes
	free text (no choices)."""
	if not choices or parse(text, choices) is not None:
		return ""
	shown = " ".join(str(text).split())
	limit = config.driverValue("driver_decision_shown_max_chars")
	if len(shown) > limit:
		shown = shown[:limit] + "..."
	return config.driverValue("driver_decision_refusal_text").format(answer=shown, choices=", ".join(
		choice if choice == RETRY else f"{choice} [note]" for choice in choices))


def answerLines(choices):
	"""One line per valid answer and its effect, for the status and the stop message."""
	texts = config.driverValue("driver_decision_choice_texts")
	return [texts[choice] for choice in choices]


def freeLines(step, role):
	"""What a free-text answer does at a stop with no choices: who reads its words, or that nobody does."""
	key = "driver_decision_role_text" if role else "driver_decision_step_text"
	return [config.driverValue(key).format(step=step, role=role)]
