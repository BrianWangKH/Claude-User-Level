#!/usr/bin/env python3
"""Replay the static rules (the ones gates/static-gate.py runs) over the last N non-merge commits of a branch, to see what
a rule would have said about changes that are already made (a rule's false-positive and hit rate before it is merged).

Usage: rule-replay.py --root <checkout> --branch <ref> --last <N> [--rule <id>] [--corpus <checkout>]
  For each of the last N non-merge commits of <ref> (git rev-list --no-merges, newest first), the commit's own change is
  judged as the gate judges a commit: the files `git diff -U0 -M --diff-filter=AMR <parent> <commit>` lists, their text at the
  commit, the added lines as the changes, the commit's parent as the base (an empty tree for a root commit), the repo's
  gate config (exclude, languages, limits) as committed at the parent and the home's quality limits; the evaluation is
  qg_static.evaluate, the one the gate calls. The duplicate rule reads the other files of its corpus from the working tree
  of --corpus (default: --root), not from the commit.
  Prints one line per finding on stdout: <commit8> TAB <path> TAB <line> TAB <rule> TAB <text>, in commit order (newest
  first), then path, then line; path and line come from the text's `path:line:` or `name (path:line):` head, empty when it
  has none. --rule keeps one rule id (any id of qg_shape.RULE_HINTS); without it every rule's findings are printed. A
  commit the engine can't evaluate prints `ERROR <commit8> <reason>` on stdout and makes the exit 1 at the end; it is never
  skipped silently. A summary (commits scanned, with a checkable change, findings) goes to stderr.
  The tool only reads: --branch is resolved once with `git rev-parse --verify --end-of-options <ref>^{commit}` and every
  later git call gets the hash; --root and --corpus are made absolute and must be git checkouts; a --branch value starting
  with - is refused. git 2.24 or later (--end-of-options) is required.
Exit: 0 the run finished (findings are data to classify, not a failure), 1 at least one commit couldn't be evaluated,
2 usage (a wrong argument, an unknown rule, a ref that names no commit, a directory that isn't a checkout, git too old).
Fails: closed — an evaluation error is printed and counted, never a quiet pass.
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402
import qg_common  # noqa: E402
import qg_shape  # noqa: E402
import qg_static  # noqa: E402

NAME = "rule-replay"
GIT_MINIMUM = (2, 24)  # --end-of-options
HEAD_TEXT = re.compile(r"^(?P<path>[^\s:()]+):(?P<line>\d+): ")  # "pkg/a.py:3: ..."
HEAD_FUNCTION = re.compile(r"^\S+ \((?P<path>[^\s()]+):(?P<line>\d+)\): ")  # "name (pkg/a.py:3): ..."
SHORT = 8


def positive(text):
	try:
		value = int(text)
	except ValueError:
		value = 0
	if value < 1:
		raise argparse.ArgumentTypeError(f"{text!r} is not a positive integer")
	return value


def commandLine():
	found = argparse.ArgumentParser(prog=NAME, description="Replay the static rules over the last N non-merge commits of a branch.")
	found.add_argument("--root", required=True, metavar="CHECKOUT", help="the checkout whose history is replayed")
	found.add_argument("--branch", required=True, metavar="REF", help="the branch (or commit) whose last commits are replayed")
	found.add_argument("--last", required=True, type=positive, metavar="N", help="how many non-merge commits")
	found.add_argument("--rule", choices=list(qg_shape.RULE_HINTS), help="only this rule's findings (default: all)")
	found.add_argument("--corpus", metavar="CHECKOUT", help="the checkout the duplicate rule reads other files from (default: --root)")
	return found


def gitIsNewEnough():
	out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
	found = re.search(r"(\d+)\.(\d+)", out)
	return found is not None and tuple(int(part) for part in found.groups()) >= GIT_MINIMUM


def checkout(cli, flag, directory):
	"""The git top level of directory (made absolute first: a name starting with - is a path, never a git option)."""
	path = os.path.realpath(directory)
	if not os.path.isdir(path):
		cli.error(f"{flag} {directory}: not a directory")
	try:
		return qg_common.git(path, "rev-parse", "--show-toplevel").strip()
	except subprocess.CalledProcessError:
		cli.error(f"{flag} {directory}: not a git checkout")


def resolve(cli, root, ref):
	"""The commit hash the branch names; a value starting with - or naming no commit is a usage error."""
	if ref.startswith("-"):
		cli.error(f"--branch {ref}: a branch or commit name, not an option")
	try:
		return qg_common.git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}").strip()
	except subprocess.CalledProcessError:
		cli.error(f"--branch {ref}: names no commit")


def parentOf(root, commit):
	"""The commit's parent, or the empty tree for a root commit."""
	parent = qg_common.git(root, "rev-parse", "--verify", "--quiet", f"{commit}^", check=False).strip()
	return parent or qg_common.git(root, "hash-object", "-t", "tree", os.devnull).strip()


def located(text):
	"""(path, line) of a finding text's head, ("", "") without one."""
	found = HEAD_TEXT.match(text) or HEAD_FUNCTION.match(text)
	return (found.group("path"), found.group("line")) if found else ("", "")


def commitFindings(root, corpus, commit, langs):
	"""(whether the commit has a checkable change, its findings) as the gate would report them; raises when it can't be
	evaluated."""
	base = parentOf(root, commit)
	text = qg_common.baseText(root, base, qg_common.CONFIG_FILE)
	config = {} if text is None else json.loads(text)
	limits = {**homeconfig.load("quality"), **qg_common.repoLimits(config.get("limits"))}
	qg_shape.checkLimits(limits)
	diff = qg_common.git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "-M", "--diff-filter=AMR", base, commit, "--")
	changes = qg_static.sourceChanges({p: lines for p, lines in qg_common.parseDiff(diff).items() if lines}, config, langs,
		lambda path: True)
	if not changes:
		return False, []
	context = {"texts": {}, "changes": changes, "base": base, "limits": limits, "langs": langs, "root": corpus,
		"exclude": config.get("exclude") or []}
	run = {"tree": commit, "findings": [], "wmc": {}, "class_wmc": {}, "limits": limits}
	qg_static.evaluate(run, context, lambda path: qg_common.git(root, "show", f"{commit}:{path}"),
		lambda path: qg_common.baseText(root, base, path))
	return True, run["findings"]


def lines(commit, findings, rule):
	"""The output lines of one commit's findings (--rule applied), sorted by path, then line."""
	rows = []
	for finding in findings:
		if rule is None or finding["rule"] == rule:
			path, line = located(finding["text"])
			rows.append((path, int(line or 0), finding["rule"], line, finding["text"].replace("\t", " ").replace("\n", " ")))
	return ["\t".join([commit[:SHORT], path, line, name, text]) for path, _, name, line, text in sorted(rows)]


def main(argv):
	cli = commandLine()
	given = cli.parse_args(argv)
	if not gitIsNewEnough():
		cli.error("git 2.24 or later is required (--end-of-options)")
	root = checkout(cli, "--root", given.root)
	corpus = root if given.corpus is None else checkout(cli, "--corpus", given.corpus)
	tip = resolve(cli, root, given.branch)
	langs = qg_common.loadLangs()
	scanned = checkable = total = failed = 0
	for commit in qg_common.git(root, "rev-list", "--no-merges", "-n", str(given.last), "--end-of-options", tip).split():
		scanned += 1
		try:
			has, findings = commitFindings(root, corpus, commit, langs)
		except Exception as error:  # a commit the engine can't judge is printed and counted, never skipped
			print(f"ERROR {commit[:SHORT]} {type(error).__name__}: {str(error).splitlines()[0] if str(error) else ''}")
			failed += 1
			continue
		out = lines(commit, findings, given.rule)
		checkable += has
		total += len(out)
		for line in out:
			print(line)
	print(f"{NAME}: {scanned} commits scanned, {checkable} with a checkable change, {total} findings"
		+ (f", {failed} could not be evaluated" if failed else ""), file=sys.stderr)
	return 1 if failed else 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
