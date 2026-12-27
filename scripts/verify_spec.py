"""How a verify spec's strings are filled and its data is copied: the planning session's dry run before hand-off
(skill repo-plan, handoff.md). The old runner that used it, hooks/gates/verify.py, is the driver's verify gate script.
Standard library only: hooks import it and a sandboxed session runs it.

Filling (fill, fillSpec): in "files", "env" and every check's "run" and "output_contains", {repo}, {data} and
{tmp} become the paths, {{ and }} become one literal brace, and any other brace is a mistake in the spec: a
mistyped placeholder ({reop}), a format conversion ({repo!r}), a JSON snippet, a shell ${VAR}, a Python set or
f-string written with single braces. Such a brace is never guessed to be literal text (a typo would then run a wrong
command) and never crashes: SpecError names the string, the brace and its position, for every such string of the
spec at once and before anything is copied or run.

Command line: `python3 verify_spec.py <worktree> <data dir>` with the spec's JSON on stdin. <data dir> is the
directory the spec's "data" names in the main checkout. It fills "files", "env" and every check's "run" and
"output_contains" as the retired verify.py did and copies the spec's data_paths into a temporary directory, then prints
the filled "env" and checks as JSON. It runs no check, and the temporary directory is removed before it exits.
Exit: 0 filled and copied; 1 the spec or its data can't be used (the reason on stderr); 2 usage.
"""
import json
import os
import shutil
import sys
import tempfile

# The brace rule itself, shared with the quality-gates config (hooks/lib/qg_common.py); next to this file.
from braces import LITERAL_HINT, badBraces, describe, fillBraces, placeholders


class SpecError(ValueError):
	"""Braces in the spec's strings that are neither a placeholder nor doubled; `problems` has one entry per string."""

	def __init__(self, problems, names):
		self.problems = list(problems)
		super().__init__("braces that are no placeholder: " + "; ".join(self.problems)
			+ f". Only {placeholders(names)} are filled; {LITERAL_HINT}")


def fillText(text, mapping, where):
	bad = badBraces(text, mapping)
	if bad:
		raise SpecError([describe(where, bad)], list(mapping))
	return fillBraces(text, mapping)


def fill(value, mapping, where="spec"):
	"""value (a string, or lists and objects of them) with the placeholders of mapping filled; where names it in a
	SpecError, which lists every string of value that can't be filled."""
	if isinstance(value, (list, dict)):
		items = enumerate(value) if isinstance(value, list) else value.items()
		out, problems = {}, []
		for key, item in items:
			try:
				out[key] = fill(item, mapping, f"{where}[{json.dumps(key, ensure_ascii=False)}]")
			except SpecError as error:
				problems += error.problems
		if problems:
			raise SpecError(problems, list(mapping))
		return list(out.values()) if isinstance(value, list) else out
	return fillText(str(value), mapping, where)


def fillSpec(spec, mapping):
	"""{"files", "env", "checks": [{"run", "output_contains"}]} of spec, filled. ValueError for a spec without the
	parts the dry run needs; SpecError listing every string that can't be filled."""
	if not isinstance(spec, dict):
		raise ValueError("the spec is not a JSON object")
	checks = spec.get("checks") or []
	if not checks:
		raise ValueError("the spec has no checks")
	for index, check in enumerate(checks):
		if not isinstance(check, dict) or not isinstance(check.get("run"), list) or not check["run"]:
			raise ValueError(f"checks[{index}] has no \"run\" list (the command's argv)")
	parts = {"files": (spec.get("files") or {}, "files"), "env": (spec.get("env") or {}, "env")}
	for index, check in enumerate(checks):
		parts[f"run {index}"] = (check["run"], f"checks[{index}].run")
		parts[f"output {index}"] = (check.get("output_contains") or [], f"checks[{index}].output_contains")
	filled, problems = {}, []
	for part, (value, where) in parts.items():
		try:
			filled[part] = fill(value, mapping, where)
		except SpecError as error:
			problems += error.problems
	if problems:
		raise SpecError(problems, list(mapping))
	return {"files": filled["files"], "env": filled["env"], "checks": [
		{"run": filled[f"run {index}"], "output_contains": filled[f"output {index}"]} for index in range(len(checks))]}


def copyData(source, dest, paths):
	"""Copies each of paths (relative to source) to the same place under dest; "." is all of source. A directory may be there
	already: dest itself for ".", or one that an earlier path brought."""
	os.makedirs(dest, exist_ok=True)
	for rel in paths:
		src = os.path.join(source, rel)
		if not os.path.exists(src):
			raise FileNotFoundError(f"data path {rel!r} not in {source}")
		target = os.path.join(dest, rel)
		if os.path.isdir(src):
			shutil.copytree(src, target, symlinks=True, dirs_exist_ok=True)
		else:
			os.makedirs(os.path.dirname(target), exist_ok=True)
			shutil.copy2(src, target)


def dryRun(spec, worktree, dataDir, scratch):
	"""{"env", "checks": [{"run", "output_contains"}]} of spec filled with paths under scratch, its data copied there."""
	mapping = {"repo": worktree, "data": os.path.join(scratch, "data"), "tmp": os.path.join(scratch, "tmp")}
	filled = fillSpec(spec, mapping)
	copyData(dataDir, mapping["data"], spec.get("data_paths") or ["."])
	return {"env": filled["env"], "checks": filled["checks"]}


def main(argv):
	if len(argv) != 3:
		print("usage: verify_spec.py <worktree> <data dir>  (the spec's JSON on stdin)", file=sys.stderr)
		return 2
	try:
		spec = json.load(sys.stdin)
		with tempfile.TemporaryDirectory(prefix="verify-spec-") as scratch:
			filled = dryRun(spec, os.path.abspath(argv[1]), argv[2], scratch)
	except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
		print(f"FAIL: {type(error).__name__}: {error}", file=sys.stderr)
		return 1
	print(json.dumps(filled, indent=1, ensure_ascii=False))
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv))
