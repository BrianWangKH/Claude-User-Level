"""The check of one referenced path in the config inventory, pure. The candidates are paths relative to the tree; the tree's
facts come from the Scope (exists, gitignored, absentPaths, runtimeTops). A candidate that exists is ref_checked; one
that doesn't is a missing_ref unless it is runtime, a settings file this machine can't see, or gitignored."""

# Claude Code's own settings at the home root: read for their commands only, and maybe hidden by a sandbox.
SETTINGS_FILES = ("settings.json",)


def checkRef(scope, rel, lineno, candidates, shown, form):
	"""Recorded as checked when any candidate exists; otherwise a finding, unless the first one is outside the tree,
	runtime, a hidden settings file or gitignored."""
	inside = [c for c in candidates if c != ".." and not c.startswith("../")]
	if not inside:
		scope.unchecked(rel, "outside the tree")
		return
	if inside[0] in scope.absentPaths:
		absentCheck(scope, rel, lineno, inside[0], shown, form)
		return
	if any(scope.exists(c) for c in inside):
		scope.add("ref_checked", rel, form)
		return
	unfoundCheck(scope, rel, lineno, inside[0], shown, form)


def absentCheck(scope, rel, lineno, path, shown, form):
	"""A path that must not exist: checked while it is absent, a finding once it exists."""
	if scope.exists(path):
		scope.add("missing_ref", rel, f"line {lineno}: {shown} ({form}; absent path present)")
	else:
		scope.add("ref_checked", rel, "absent path")


def unfoundCheck(scope, rel, lineno, target, shown, form):
	"""A candidate that doesn't exist: not checked when it is runtime, a settings file or gitignored; else a finding."""
	top = target.split("/")[0]
	if top in scope.runtimeTops:
		scope.unchecked(rel, "runtime path")
	elif top in SETTINGS_FILES:
		scope.unchecked(rel, "settings file not visible here")
	elif scope.gitignored(target):
		scope.unchecked(rel, "gitignored")
	else:
		scope.add("missing_ref", rel, f"line {lineno}: {shown} ({form})")
