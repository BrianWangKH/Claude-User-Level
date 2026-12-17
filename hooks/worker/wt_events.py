#!/usr/bin/env python3
"""What happened in the topic queue and flow configuration, for the person and the planning session.

Usage:
  wt_events.py emit <main checkout> <kind> <topic> <text>   (queue and configuration hooks import emit())
  UserPromptSubmit (hook-entry.py's `prompt` entry calls hookOutput; stdin JSON when run alone): in the main checkout, adds the events since the last prompt to the
  person's prompt as context, so the planning session knows what changed without a turn of its own.
The log is <main>/.hook-only/events.jsonl, one {"t", "kind", "topic", "text"} per line, appended by hooks only (agents cannot write .hook-only/). Current event kinds are queue-started, queue-failed, setting-loosened, setting-invalid and cgroup-off. The prompt hook and wt-pane mod keep separate offsets and display new lines; old log rows remain readable but no longer drive worker lifecycle behavior.
Fails open (stderr): a missing event never stops a run or a prompt.
Kind: rule — records current queue and configuration events and shows the new ones to the person
"""
import json
import sys
import time
from pathlib import Path

ATTENTION = {"queue-failed", "setting-loosened", "setting-invalid", "cgroup-off"}
MAX_CONTEXT_EVENTS = 20


def logFile(mainDir):
	return Path(mainDir) / ".hook-only" / "events.jsonl"


def emit(mainDir, kind, topic, text):
	"""Append one event; never raises."""
	try:
		path = logFile(mainDir)
		path.parent.mkdir(parents=True, exist_ok=True)
		with open(path, "a", encoding="utf-8") as f:
			f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, "topic": topic,
				"text": str(text)[:300]}, ensure_ascii=False) + "\n")
	except OSError as error:
		print(f"wt_events: not recorded ({error})", file=sys.stderr)


def needsAttention(event):
	"""Whether a current queue or flow-configuration event needs the person's attention."""
	return event.get("kind") in ATTENTION


def since(mainDir, offset):
	"""(events after byte offset, new offset). A log shorter than offset (replaced) is read from the start."""
	path = logFile(mainDir)
	try:
		size = path.stat().st_size
	except OSError:
		return [], 0
	if offset > size:
		offset = 0
	with open(path, "rb") as f:
		f.seek(offset)
		data = f.read()
	end = data.rfind(b"\n") + 1  # a line still being written waits for the next read
	events = []
	for line in data[:end].decode("utf-8", errors="replace").splitlines():
		try:
			events.append(json.loads(line))
		except ValueError:
			continue
	return events, offset + end


def promptContext(mainDir):
	"""The context line for the person's next prompt, advancing the hook's place; None when nothing new."""
	place = Path(mainDir) / ".hook-only" / "events.prompt-offset"
	try:
		offset = int(place.read_text().strip())
	except (OSError, ValueError):
		offset = 0
	events, offset = since(mainDir, offset)
	place.parent.mkdir(parents=True, exist_ok=True)
	place.write_text(f"{offset}\n")
	if not events:
		return None
	shown = events[-MAX_CONTEXT_EVENTS:]
	lines = [("! " if needsAttention(e) else "- ") + f"{e.get('t', '')[11:16]} {e.get('topic', '')} {e.get('kind', '')}: {e.get('text', '')}"
		for e in shown]
	more = f" ({len(events) - len(shown)} earlier ones left out)" if len(events) > len(shown) else ""
	return ("wt events since the last prompt" + more + " (lines with ! need the person; mention them):\n"
		+ "\n".join(lines))


def hookOutput(data):
	"""The UserPromptSubmit output for this prompt (hook-entry.py's `prompt` entry), or None."""
	if data.get("hook_event_name") != "UserPromptSubmit":
		return None
	cwd = Path(data.get("cwd") or ".").resolve()
	if not (cwd / ".git").is_dir():  # the main checkout only: a worktree's .git is a file
		return None
	text = promptContext(cwd)
	if text:
		return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}
	return None


def hook(data):
	output = hookOutput(data)
	if output:
		print(json.dumps(output))


def main(argv):
	if len(argv) == 6 and argv[1] == "emit":
		emit(argv[2], argv[3], argv[4], argv[5])
		return
	if len(argv) == 1:
		hook(json.load(sys.stdin))
		return
	sys.exit("usage: wt_events.py emit <main> <kind> <topic> <text>, or as a UserPromptSubmit hook")


if __name__ == "__main__":
	try:
		main(sys.argv)
	except Exception as error:
		print(f"wt_events error (ignored): {error}", file=sys.stderr)
	sys.exit(0)
