"""The role guard of the driver: after-the-fact checks on what a role changed, as a script node pair.

roleSnapshotNode runs before a role's LLM node. It stores in the graph key role_snapshot the refs this checkout
depends on (HEAD, the checked-out branch, the stash entries of that branch), the dirty files with a content hash,
the untracked sandbox placeholders, and the guard file as committed at the diff base. roleCompareNode runs after the
role's LLM node: it compares the new snapshot with the saved one. This detects changes that persist after the
role returns, regardless of which tool made them.

| role                  | must stay unchanged                                                              |
|-----------------------|----------------------------------------------------------------------------------|
| contains "reviewer"   | refs and every file                                                              |
| developer             | refs, "tests" and "qaConfig" paths                                               |
| qa                    | refs, "qaConfig" paths and every path outside "tests" and "shared"                |
| hot-fix-worker        | refs, "qaConfig" paths and protected project configuration                       |

A change to a protected project config path (driver_role_guard_project_config_paths) by any implementation role is an alert.
"shared" changes are reminders (notice), never findings. Without the guard file at the diff base only refs are
checked, and a reminder says so.

The guard file is read at the diff base (merge-base of HEAD and driver_base_ref, the rule git.readGuard uses), never
from the working tree. The snapshot keeps it, so the compare uses the committed copy whatever the role edited.

Path matching is the rule of scripts/path_patterns.py (pathMatches, re-implemented here): a plain entry is the path
itself or a directory prefix ("tests" and "tests/" alike); a glob keeps `*` and `?` inside one path segment, and `**/`
is any depth including the root (`**/*_test.go` matches `a_test.go` and `pkg/a_test.go`).

Sandbox placeholders (an untracked 0-byte read-only file or a special file, the rule of scripts/sandbox_placeholder.py)
are kept apart in the snapshot and are no change, except inside the protected test paths (tests and qaConfig).

Outcomes (state key role_guard_outcome): clean; notice (reminders only, in role_guard_reminders); alert (the findings
in message, joined); error (a snapshot or compare that could not be made: the reason in message). An error is never a
pass. Findings follow the graph's failure edge.

Pure decisions are here; every git call goes through an injected runner, runner(cwd, *args, stdin=None) -> stdout text,
which raises git.GitError on a failed command; the default is git.git.
"""

import hashlib
import json
import os
import re
import stat

from driver import config, git

CLEAN = "clean"
NOTICE = "notice"
ALERT = "alert"
ERROR = "error"

REVIEWER = "reviewer"  # internal kinds of role
DEVELOPER = "developer"
QA = "qa"
HOT_FIX = "hot-fix-worker"

DETACHED = "detached"  # the snapshot's branch value for a detached HEAD
NO_COMMIT = "none"  # the snapshot's head value for an unborn branch
WRITE_BITS = 0o222  # any write permission bit: a placeholder has none (the rule of scripts/sandbox_placeholder.py)
GUARD_KEYS = ("tests", "qaConfig", "shared")  # the guard file's schema names; the rules below name them


def text(key, **values):
	"""A message template of home.json driver, filled in."""
	return config.driverValue(key).format(**values)


def joined(paths):
	return ", ".join(paths)


def isGlob(pattern):
	return "*" in pattern or "?" in pattern


def globRegex(pattern):
	"""The regex of a glob entry: anchored at both ends, or only at the start for a directory glob (a trailing "/"),
	which then matches every path below a directory the glob names."""
	out, i = "", 0
	while i < len(pattern):
		if pattern.startswith("**/", i):
			out += "(?:.*/)?"
			i += 3
		elif pattern.startswith("**", i):
			out += ".*"
			i += 2
		elif pattern[i] == "*":
			out += "[^/]*"
			i += 1
		elif pattern[i] == "?":
			out += "[^/]"
			i += 1
		else:
			out += re.escape(pattern[i])
			i += 1
	return re.compile(out if pattern.endswith("/") else out + r"\Z")


def pathMatches(path, pattern):
	"""The one rule for guard-file entries (repo-relative, "/"-separated; see the module doc)."""
	if isGlob(pattern):
		return globRegex(pattern).match(path) is not None
	if pattern.endswith("/"):
		return path.startswith(pattern)
	return path == pattern or path.startswith(pattern + "/")


def entry(value):
	"""A plain entry loses its trailing "/", so "tests/" also covers a path that is exactly "tests"; a glob keeps it."""
	value = str(value)
	return value if isGlob(value) else value.rstrip("/")


def matchesAny(path, entries):
	return any(pathMatches(path, one) for one in entries)


def roleKind(role):
	"""The guard kind for a role name (config driver_role_guard_*), else None."""
	if role == HOT_FIX:
		return HOT_FIX
	if config.driverValue("driver_role_guard_reviewer_marker") in role:
		return REVIEWER
	if role == config.driverValue("driver_role_guard_developer_role"):
		return DEVELOPER
	if role == config.driverValue("driver_role_guard_qa_role"):
		return QA
	return None


def projectConfigPaths():
	"""The protected project config entries, normalised by entry(). ValueError for a value that is not a list of
	non-empty strings (the compare then stops as an error)."""
	given = config.driverValue("driver_role_guard_project_config_paths")
	if not isinstance(given, list) or not all(isinstance(one, str) and one.strip() for one in given):
		raise ValueError("driver_role_guard_project_config_paths must be a list of non-empty strings")
	return [entry(one) for one in given]


def isPlaceholder(path):
	"""The rule of scripts/sandbox_placeholder.py: an existing regular file of size 0 with no write bit, or a special file
	(neither a regular file, a directory nor a symlink). A path that cannot be read is not a placeholder."""
	try:
		info = os.lstat(path)
	except OSError:
		return False
	mode = info.st_mode
	if stat.S_ISREG(mode):
		return info.st_size == 0 and mode & WRITE_BITS == 0
	return not (stat.S_ISDIR(mode) or stat.S_ISLNK(mode))


def fileHash(path):
	if os.path.islink(path):
		return "link:" + os.readlink(path)
	if not os.path.isfile(path):
		return "missing"
	digest = hashlib.sha256()
	with open(path, "rb") as handle:
		for chunk in iter(lambda: handle.read(1 << 20), b""):
			digest.update(chunk)
	return digest.hexdigest()


def dirtyFiles(cwd, runner):
	"""({path: "<XY> <content hash>"}, sorted placeholder paths) for every path git status reports. Paths under the
	ignored patterns (the driver's own state) are skipped; a path that also has a tracked entry is never a placeholder."""
	out = runner(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")
	fields = out.split("\0")
	ignored = config.driverValue("driver_role_guard_ignored_patterns")
	files, placeholders = {}, set()
	index = 0
	while index < len(fields):
		field = fields[index]
		index += 1
		if len(field) < 4:
			continue
		code, path = field[:2], field[3:]
		if matchesAny(path, ignored):
			continue
		if code == "??" and isPlaceholder(os.path.join(cwd, path)):
			placeholders.add(path)
			continue
		files[path] = f"{code} {fileHash(os.path.join(cwd, path))}"
		if code[0] in "RC" and index < len(fields):
			# Rename or copy: the next field is the source path.
			source = fields[index]
			index += 1
			files[source] = f"{code}-source {fileHash(os.path.join(cwd, source))}"
	return files, sorted(placeholders - set(files))


def headOf(cwd, runner):
	"""The commit HEAD names, or NO_COMMIT when HEAD does not resolve (an unborn branch)."""
	try:
		return runner(cwd, "rev-parse", "-q", "--verify", "HEAD").strip()
	except git.GitError:
		return NO_COMMIT


def branchOf(cwd, runner):
	"""The full ref HEAD points at, or DETACHED."""
	try:
		return runner(cwd, "symbolic-ref", "-q", "HEAD").strip()
	except git.GitError:
		return DETACHED


def branchName(ref):
	"""The short name of a checked-out ref; the detached label for a detached HEAD."""
	prefix = config.driverValue("driver_role_guard_branch_prefix")
	if ref.startswith(prefix):
		return ref[len(prefix):]
	return config.driverValue("driver_role_guard_detached_label")


def ownStash(cwd, runner, name):
	"""The stash entries of this checkout's branch as [sha, subject]. An entry whose branch cannot be read counts as this
	branch's (fail closed). Entries of other branches belong to another worktree and are not kept."""
	pattern = re.compile(config.driverValue("driver_role_guard_stash_subject_pattern"))
	entries = []
	for line in runner(cwd, "stash", "list", "--format=%H%x09%gs").splitlines():
		sha, _, subject = line.partition("\t")
		if not sha:
			continue
		match = pattern.match(subject)
		if match is None or match.group(1) == name:
			entries.append([sha, subject])
	return entries


def mergeBase(cwd, runner):
	return runner(cwd, "merge-base", "HEAD", config.driverValue("driver_base_ref")).strip()


def readGuard(cwd, runner):
	"""The guard file as committed at the diff base, its three lists normalised by entry(); None when the base has no such
	file. ValueError for a file that is not valid JSON, not an object, or a key that is not a list of non-empty strings:
	a guard that cannot be read protects nothing the check can see, so the caller stores it as an error."""
	base = mergeBase(cwd, runner)
	guardFile = config.driverValue("driver_role_guard_paths_file")
	if not runner(cwd, "ls-tree", "--name-only", base, guardFile).strip():
		return None
	given = json.loads(runner(cwd, "show", f"{base}:{guardFile}"))
	if not isinstance(given, dict):
		raise ValueError(f"{guardFile} is not a JSON object")
	guard = {}
	for key in GUARD_KEYS:
		value = given.get(key) or []
		if not isinstance(value, list) or not all(isinstance(one, str) and one.strip() for one in value):
			raise ValueError(f"{guardFile}: key {key!r} is not a list of non-empty strings")
		guard[key] = [entry(one) for one in value]
	return guard


def snapshot(cwd, runner):
	"""The checkout's state for one role's round (module doc). Raises for anything that cannot be read."""
	files, placeholders = dirtyFiles(cwd, runner)
	branch = branchOf(cwd, runner)
	return {
		"head": headOf(cwd, runner),
		"branch": branch,
		"stash": ownStash(cwd, runner, branchName(branch)),
		"files": files,
		"placeholders": placeholders,
		"guard": readGuard(cwd, runner),
	}


def refFindings(before, after):
	"""The alerts about HEAD, the checked-out branch and the stash entries of this branch."""
	alerts = []
	if before["head"] != after["head"]:
		alerts.append(text("driver_role_guard_head_moved_text", before=before["head"][:10], after=after["head"][:10]))
	if before["branch"] != after["branch"]:
		alerts.append(text("driver_role_guard_branch_changed_text", before=before["branch"], after=after["branch"]))
	old = {sha: subject for sha, subject in before["stash"]}
	new = {sha: subject for sha, subject in after["stash"]}
	words = config.driverValue("driver_role_guard_stash_change_words")
	for sha in sorted(set(new) - set(old)):
		alerts.append(text("driver_role_guard_stash_text", change=words["created"], subject=new[sha] or sha[:10]))
	for sha in sorted(set(old) - set(new)):
		alerts.append(text("driver_role_guard_stash_text", change=words["removed"], subject=old[sha] or sha[:10]))
	return alerts


def changedPaths(before, after):
	"""The paths whose status or content changed. A placeholder appearing or vanishing counts only inside the protected
	test paths (tests and qaConfig); without the guard file nothing is protected, so placeholders are ignored."""
	paths = set(before["files"]) | set(after["files"])
	changed = {p for p in paths if before["files"].get(p, "clean") != after["files"].get(p, "clean")}
	guard = before["guard"]
	if guard is not None:
		protected = guard["tests"] + guard["qaConfig"]
		moved = set(before["placeholders"]) ^ set(after["placeholders"])
		changed |= {p for p in moved if matchesAny(p, protected)}
	return sorted(changed)


def evaluate(kind, before, after, projectConfig):
	"""(alerts, reminders), both lists of short findings (module doc). Hot fixes own tests and production code, never qaConfig."""
	alerts = refFindings(before, after)
	changed = changedPaths(before, after)
	if kind == REVIEWER:
		if changed:
			alerts.append(text("driver_role_guard_files_changed_text", paths=joined(changed)))
		return alerts, []
	hits = sorted({e for p in changed for e in projectConfig if matchesAny(p, [e])})
	if hits:
		alerts.append(text("driver_role_guard_project_config_text", paths=joined(hits)))
	guard = before["guard"]
	if guard is None:
		return alerts, [text("driver_role_guard_no_guard_text", file=config.driverValue("driver_role_guard_paths_file"))]
	protected = guard["tests"] + guard["qaConfig"]
	shared = guard["shared"]
	reminders = []
	sharedChanged = [p for p in changed if matchesAny(p, shared) and not matchesAny(p, protected)]
	if sharedChanged:
		reminders.append(text("driver_role_guard_shared_text", paths=joined(sharedChanged)))
	alerts.extend(scopeAlerts(kind, changed, guard, projectConfig))
	return alerts, reminders


def scopeAlerts(kind, changed, guard, projectConfig):
	"""Test and gate settings (qaConfig) belong to no role: they are set up with the person when the repo is planned."""
	if kind == DEVELOPER:
		return pathAlerts("driver_role_guard_protected_changed_text",
			[p for p in changed if matchesAny(p, guard["tests"] + guard["qaConfig"])])
	settings = [p for p in changed if matchesAny(p, guard["qaConfig"])]
	alerts = pathAlerts("driver_role_guard_settings_changed_text", settings)
	if kind == QA:
		allowed = guard["tests"] + guard["shared"] + projectConfig
		alerts += pathAlerts("driver_role_guard_outside_changed_text",
			[p for p in changed if p not in settings and not matchesAny(p, allowed)])
	return alerts


def pathAlerts(key, paths):
	return [text(key, paths=joined(paths))] if paths else []


def update(status, message="", reminders=()):
	"""The state update of one guard outcome."""
	return {"role_guard_outcome": status, "message": message, "role_guard_reminders": list(reminders)}


def makeSnapshotNode(runner=git.git):
	"""The snapshot node kind: stores snapshot() in role_snapshot. A failure is stored as an error ({"error": text}), which
	the compare node turns into an error outcome: a snapshot that cannot be made is never a pass."""

	def node(state):
		try:
			return {"role_snapshot": snapshot(state["cwd"], runner)}
		except Exception as error:  # any failure is kept for the compare; nothing here can pass
			return {"role_snapshot": {"error": str(error)}}

	return node


def makeCompareNode(role, runner=git.git):
	"""The compare node kind for one role: takes a second snapshot and applies evaluate to it and to role_snapshot."""
	kind = roleKind(role)
	if kind is None:
		raise ValueError(f"role {role!r} has no role guard")

	def node(state):
		try:
			before = state.get("role_snapshot")
			if not before:
				raise RuntimeError("no start snapshot (the snapshot node did not run)")
			if "error" in before:
				raise RuntimeError(f"start snapshot failed: {before['error']}")
			after = snapshot(state["cwd"], runner)
			alerts, reminders = evaluate(kind, before, after, projectConfigPaths())
		except Exception as error:  # a compare that cannot be made is an error, never a pass
			return update(ERROR, f"{config.driverValue('driver_role_guard_error_reason')}: {error}")
		if alerts:
			return update(ALERT, "; ".join(alerts))
		if reminders:
			return update(NOTICE, "", reminders)
		return update(CLEAN)

	return node
