#!/usr/bin/env python3
"""Answers typed `wt` prompts registered in settings.json.

Kind: flow — handles typed worktree control prompts
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import launch_guard  # noqa: E402
import homeconfig  # noqa: E402
import wt_controls  # noqa: E402
import wt_topics  # noqa: E402

COMMAND = re.compile(r"^\s*wt\s+(launch|resume|stop)\s+([a-z0-9][a-z0-9-]{0,63})(?:\s+(.+?))?\s*$")  # the decision: resume only
ANSWER = re.compile(r"^\s*wt\s+(resume)\s+([a-z0-9][a-z0-9-]{0,63})\s+(.+?)\s*$", re.DOTALL)  # an answer may take several lines
MERGE = re.compile(r"^\s*wt\s+merge\s+([a-z0-9][a-z0-9-]{0,63})\s*$")
ENVIRONMENT = re.compile(r"^\s*wt\s+env\b")
# nosemgrep: regex_dos — digits and separators are disjoint and the reason ends the pattern; 100k adversarial tokens took under 50 ms.
ENVIRONMENT_APPROVE = re.compile(r"^\s*wt\s+env\s+approve\s+([a-z0-9][a-z0-9-]{0,63})(?:\s+([a-z][a-z-]*)(?:\s+(\d+(?:[\s,]+\d+)*))?)?"
                                 r"\s+--\s+(\S.*)", re.DOTALL)  # a reason may take several lines
ENVIRONMENT_TEST = re.compile(r"^\s*wt\s+env\s+test\s+([a-z0-9][a-z0-9-]{0,63})\s*$")
ENVIRONMENT_FORMS = ("wt env approve <topic> -- <reason> (each case red-green); wt env approve <topic> green-green [<numbers>] -- <reason> "
                     "(only for the cases with these numbers in the list, without numbers for all); wt env test <topic>")
QUEUE = re.compile(r"^\s*wt\s+queue(?:\s+drop\s+[a-z0-9][a-z0-9-]{0,63}|(?:\s+[a-z0-9][a-z0-9-]{0,63})*)\s*$")
STATUS = re.compile(r"^\s*wt\s+status(?:\s+([a-z0-9][a-z0-9-]{0,63}))?\s*$")
def done(context=None, block=None):
    """The answer to a wt prompt."""
    if block:
        print(json.dumps({"decision": "block", "reason": f"wt: {block}"}))
    elif context:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit", "additionalContext": f"wt: {context}"}}))
    sys.exit(0)


def promote_first(words, main_dir):
    """`wt queue first <topic>` (module doc): the topic moves to the front of the driver's merge queue, behind the run
    that merges now. Exactly one word after `first`: a topic named first is never read as the word, and `first` with
    any other count is refused, so nothing is queued by mistake. Starts nothing; the answer is shown to the person only."""
    if len(words) != 1:
        done(block=f"queue: `wt queue first <topic>` takes exactly one topic (got {len(words)}); `first` always means "
                   "this form, so a topic named first can't be queued in the start queue")
    _ok, text = wt_controls.driverPromote(main_dir, words[0])  # the driver's answer or its refusal, shown as it is
    done(block=f"queue: {text}")


def queue_command(prompt, main_dir):
    """`wt queue ...` (module doc). None of it enters the session: the answer is shown to the person only
    (a block), so a queue press costs no model turn. Nobody waits on queued runs in the
    planning session; driver status, plans/friction.md, the pane and `wt queue` carry the results."""
    import wt_queue
    words = prompt.split()[2:]
    if words[:1] == ["first"]:  # the merge queue, not the start queue
        promote_first(words[1:], main_dir)
    try:
        if not words:
            # Showing starts what may start too: after a person merges a held topic by hand no run ends,
            # so nothing else would start its dependents.
            started = [r for r in wt_queue.tick(main_dir) if "started" in r]
            rows = wt_queue.status(main_dir)["items"]
            lines = [f"{r['topic']}: {r.get('state', 'error')}"
                     + (f" ({r['why']})" if r.get("why") else "")
                     + (f" ERROR {r['error']}" if r.get("error") else "") for r in rows]
            done(block=("started now: " + ", ".join(r["topic"] for r in started) + ". " if started else "")
                 + "queue: " + ("; ".join(lines) if lines else "empty"))
        if words[0] == "drop":
            wt_queue.drop(main_dir, words[1])
            done(block=f"queue: {words[1]} dropped")
        wt_queue.add(main_dir, words)
    except wt_queue.Refused as error:
        done(block=f"queue: {error}")
    try:
        ticked = wt_queue.tick(main_dir)
    except homeconfig.ConfigError as error:  # the topics are in the queue already: the answer says so
        configRefusal(prompt, error, f"queued {', '.join(words)}, but nothing starts while a setting can't be read")
    report = []
    for row in ticked:
        if "started" in row:
            report.append(f"{row['topic']} started: {row['started']}")
        elif "waits" in row:
            report.append(f"{row['topic']} waits: {row['waits']}")
        else:
            report.append(f"{row['topic']} not started: {row['error']}")
    done(block="queued " + ", ".join(words) + ". " + " | ".join(report)
         + ". `wt queue` or the pane shows the queue and starts what may start now.")


def driveRun(action, topic, decision, mainDir):
    """`wt launch | resume | stop <topic>` through the LangGraph driver (module doc, driver/minor_fix_run.py). Every
    answer ends the process (done): a refusal is a block with its reason, nothing is started then.
    launch: start --background; the driver takes the branch from the plan's Branch line and makes the branch and the
    worktree itself (no branch or worktree is looked for here). resume: a stopped run gets the driver's resume
    (--background); a run waiting at an interrupt gets answer with the person's decision text after the topic.
    stop: the driver's stop (synchronous: its grace period)."""
    if action == "stop":
        code, out, err = wt_controls.driverCommand(mainDir, ["stop", "--topic", topic], wt_controls.STOP_TIMEOUT)
        if code != 0:
            done(block=f"stop {topic}: {(err or out).strip()[-400:]}")
        done(context=f"stop {topic}:\n{out.strip()}")
    checkedFlowMode(topic, mainDir, action)
    worktree = wt_topics.worktreeOf(mainDir, topic)
    if worktree.is_dir():
        unsafe = launch_guard.refusal(worktree) if (worktree / ".git").is_file() else None  # no role loads uncommitted config
        if unsafe:
            done(block=f"{action} {topic}: {unsafe}; nothing was started")
    if decision and action != "resume":
        done(block=f"{action} takes only the topic: wt {action} {topic}")
    if action == "launch":
        args, why = wt_controls.driverStartArgs(mainDir, topic)
        if args is None:
            done(block=f"launch {topic}: {why}; nothing was started")
        code, out, err = wt_controls.driverCommand(mainDir, args, wt_controls.START_TIMEOUT)
        if code != 0:
            done(block=f"launch {topic}: {(err or out).strip()[-400:]}")
        done(context=f"launch {topic}:\n{out.strip()}")
    doc, why = wt_controls.driverStatus(mainDir, topic)
    if doc is None:
        done(block=f"resume {topic}: no run to resume ({why}); wt launch {topic} starts one")
    state = doc.get("state")
    if state == "running":
        done(block=f"resume {topic}: the run is running (wt status {topic}); wt stop {topic} ends it")
    if state == "stopped":
        code, out, err = wt_controls.driverCommand(mainDir, ["resume", "--topic", topic, "--background"],
            wt_controls.START_TIMEOUT)
        if code != 0:
            done(block=f"resume {topic}: {(err or out).strip()[-400:]}")
        done(context=f"resume {topic}:\n{out.strip()}")
    if state != "waiting":
        done(block=f"resume {topic}: the run is {state}: nothing to resume")
    if not decision:
        done(block="\n".join([f"resume {topic}: the run waits at {doc.get('node')}; type wt resume {topic} <decision>",
            *doc.get("answers", [])]))
    code, out, err = wt_controls.driverCommand(mainDir, ["answer", "--topic", topic, f"--decision={decision}", "--background"],
        wt_controls.START_TIMEOUT)
    if code != 0:
        done(block=f"resume {topic}: {(err or out).strip()[-400:]}")
    done(context=f"resume {topic}:\n{out.strip()}")


def statusCommand(topic, mainDir):
    """`wt status [<topic>]`: each topic's driver run from its status --json (module doc). Display only, nothing decides on it."""
    topics = [topic] if topic else wt_topics.topics(mainDir)
    if not topics:
        done(context="status: no topic has a worktree or a run")
    views = []
    for name in topics:
        doc, why = wt_controls.driverStatus(mainDir, name)
        if doc is None:
            views.append(f"{name}: {why}")
            continue
        lines = [f"{name}: {doc.get('state')}", f"node: {doc.get('node') or 'none'}",
            f"rounds: {doc.get('rounds', 0)}, flow judge calls: {doc.get('judge_calls', 0)}"]
        if doc.get("waiting_for"):
            lines.append(f"waiting for: {doc['waiting_for']}")
        if doc.get("message"):
            lines.append(f"message: {doc['message']}")
        if doc.get("answers"):
            lines += [f"answers (wt resume {name} <answer>):", *(f"  {line}" for line in doc["answers"])]
        for gate, text in sorted((doc.get("gate_warnings") or {}).items()):
            lines.append(f"not checked: {gate}: {text}")
        if doc.get("outcome"):
            lines.append(f"outcome: {doc['outcome']}")
        views.append("\n".join(lines))
    done(context="status (the driver's status --json; relay it, nothing was changed):\n\n" + "\n\n".join(views))



def merge_command(topic, main_dir):
    """`wt merge <topic>` (module doc): the person's approval of a held merge, through the driver's merge command (the same
    way wt resume and wt stop call it: wt_controls.driverCommand). Its refusal (no run, or a run not stopped for review) is
    the block; its start is the context."""
    checkedFlowMode(topic, main_dir, "merge")
    doc, why = wt_controls.driverStatus(main_dir, topic)
    if doc is None:
        done(block=f"merge {topic}: no driver run to approve ({why})")
    code, out, err = wt_controls.driverCommand(main_dir, ["merge", "--topic", topic, "--background"],
        wt_controls.START_TIMEOUT)
    if code != 0:
        done(block=f"merge {topic}: {(err or out).strip()[-400:]}")
    done(context=f"merge {topic}:\n{out.strip()}")


def environmentCommand(prompt, main_dir):
    """`wt env approve <topic> ...` and `wt env test <topic>`: the person's approval of the environment tests a stop lists, and
    the start of the approved ones. The driver decides both (environment_node.py): its refusal is the block. A text that is
    neither form starts nothing and shows the forms."""
    approval, test = ENVIRONMENT_APPROVE.match(prompt), ENVIRONMENT_TEST.match(prompt)
    if approval:
        topic, mode, cases, reason = approval.groups()
        reason = reason.rstrip()
        args = ["environment-approve", "--topic", topic, *([f"--mode={mode}"] if mode else []),
                *([f"--cases={','.join(re.findall('[0-9]+', cases))}"] if cases else []), f"--reason={reason}"]
    elif test:
        topic = test.group(1)
        args = ["environment-test", "--topic", topic]
    else:
        done(block=f"env: not a form of this command: {ENVIRONMENT_FORMS}")
    checkedFlowMode(topic, main_dir, "env")
    doc, why = wt_controls.driverStatus(main_dir, topic)
    if doc is None:
        done(block=f"env {topic}: no driver run ({why})")
    code, out, err = wt_controls.driverCommand(main_dir, [*args, "--background"], wt_controls.START_TIMEOUT)
    if code != 0:
        done(block=f"env {topic}: {(err or out).strip()[-400:]}")
    done(context=f"env {topic}:\n{out.strip()}")


def main():
    data = json.load(sys.stdin)
    try:
        answerPrompt(data)
    except homeconfig.ConfigError as error:
        configRefusal(data.get("prompt", ""), error)


def configRefusal(prompt, error, outcome="refused, a setting can't be read"):
    """A wt prompt whose settings can't be read (module doc): one line on stderr (the command, what happened, the
    error), the config mode's line after it while it isn't DEV (as done() adds it), exit 2."""
    command = " ".join(prompt.split()[:2])
    print(f"{command}: {outcome}: {error}", file=sys.stderr)
    sys.exit(2)


def checkedFlowMode(topic, main_dir, action):
    """Validate the topic's mode before a driver command can create or change run state."""
    worktree = wt_topics.worktreeOf(main_dir, topic)
    checkout = worktree if worktree.is_dir() else main_dir
    try:
        homeconfig.flowMode(str(checkout))
    except homeconfig.ConfigError as error:
        prefix = f"merge: {topic}" if action == "merge" else topic
        done(block=f"{prefix}: the flow mode can't be read ({error}); nothing was started or stopped")


def answerPrompt(data):
    """A typed `wt ...` prompt (module doc); every answer ends the process (done)."""
    prompt = data.get("prompt", "")
    if QUEUE.match(data.get("prompt", "")):
        queue_command(data["prompt"], Path(data["cwd"]).resolve())
    asked = STATUS.match(data.get("prompt", ""))
    if asked:
        statusCommand(asked.group(1), Path(data["cwd"]).resolve())
    merging = MERGE.match(data.get("prompt", ""))
    if merging:
        merge_command(merging.group(1), Path(data["cwd"]).resolve())
    if ENVIRONMENT.match(prompt):
        environmentCommand(prompt, Path(data["cwd"]).resolve())
    match = COMMAND.match(prompt) or ANSWER.match(prompt)
    if not match:
        sys.exit(0)
    action, topic, decision = match.groups()

    main_dir = Path(data["cwd"]).resolve()
    driveRun(action, topic, decision, main_dir)  # launch, resume and stop run through the driver (module doc); done() ends


if __name__ == "__main__":
    main()
