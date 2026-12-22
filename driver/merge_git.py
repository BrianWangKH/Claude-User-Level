"""The git work of the local merge, in Python: the facts the merge checks read (runFacts) and the merge itself with its
proof (runMerge). The merge intent lets provenMerge recover a completed merge if the process stops before
writing the result record. No judgement lives here: whether a branch may merge is decided by merge_checks (the route) over these facts.

Both functions return a Run whose stdout is one JSON object in the merge-gate CLI's shape, with its exit codes
(driver_merge_gate_exit_codes), so local_merge_node.factsOf and mergeResultOf check them unchanged. facts: done gives the
facts, error gives an error object. merge: done gives merged, refused gives a refusal with its reason, error gives an
error. Nothing is guessed: a git failure, a state file that cannot be read, or git output that cannot be trusted (anything
on stderr of a call that exits 0) is an error, never a fact and never a merge.

Every git call runs with the repository's hooks off (core.hooksPath=/dev/null). A merge runs under the main checkout's lock
(<main>/.hook-only/auto-merge/lock), is --no-ff of exactly the checked commit, and must leave the merge commit with exactly
the target's head before it and the checked commit as its second parent; only then is its record appended.
"""

import datetime
import errno
import fcntl
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from typing import NamedTuple

from driver import config, merge_checks

# Protocol names: the auto-merge state that agent-guard, wt_queue and the older hooks read. Not settings.
STATE_DIR = (".hook-only", "auto-merge")
RECORDS = "merges.jsonl"
LOCK = "lock"
INTENT = "intent-{topic}-{run}.json"
MERGED_BY = "merge-gate"
REF_HEADS = "refs/heads/"
NO_LOCKS = {"GIT_OPTIONAL_LOCKS": "0"}  # git status may not rewrite the index
STATUS_LETTERS = b" MTADRCU?!"
RENAME_LETTERS = b"RC"
UNTRACKED = b"??"
WRITE_BITS = 0o222
LINE_CHARS = 120
ERROR_TEXT_CHARS = 300
COMMIT_ID = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")


class Run(NamedTuple):
	code: int
	stdout: str
	stderr: str


class Merged(NamedTuple):
	commit: str
	already: bool
	branch: str


class Quality(NamedTuple):
	file: object  # the quality file at the base as a dict, or None
	detected: list
	exclude: list
	hold: list
	gatePresent: bool


class Since(NamedTuple):
	paths: list
	handResolved: list


class Refused(Exception):
	"""A merge condition is not met: exit "refused", nothing is merged."""


class Failed(Exception):
	"""A failure to find out or to merge: exit "error", nothing is merged."""


# ---- git calls -----------------------------------------------------------------------------------------------------

def _call(cwd, args, env=None):
	"""git -C cwd with the repository's hooks off: the completed process. Failed only when git cannot be started."""
	fullEnv = {**os.environ, **(env or {})}
	try:
		return subprocess.run(["git", "-C", str(cwd), "-c", "core.hooksPath=/dev/null", *args], capture_output=True,
			env=fullEnv, check=False)
	except OSError as error:
		raise Failed(f"git can't be run: {error}")


def _argText(arg):
	return arg.decode("utf-8", "replace") if isinstance(arg, bytes) else str(arg)


def _firstLine(raw):
	lines = raw.decode("utf-8", "replace").strip().splitlines()
	return lines[0] if lines else ""


def _failure(args, stderr):
	call = " ".join(_argText(arg) for arg in args[:3])
	return f"git {call} failed: {_firstLine(stderr)[:ERROR_TEXT_CHARS]}"


def _out(cwd, *args, env=None):
	"""The stdout bytes of a git call that exits 0. Any other exit, or anything on stderr, is a Failed."""
	done = _call(cwd, args, env)
	if done.returncode != 0:
		raise Failed(_failure(args, done.stderr))
	if done.stderr.strip():
		raise Failed(f"git {_argText(args[0])} said something, so its output may be incomplete: {_firstLine(done.stderr)}")
	return done.stdout


def _text(cwd, *args):
	return _out(cwd, *args).decode("utf-8", "replace").strip()


def _probe(cwd, *args):
	"""The trimmed stdout of a call where exit 1 with no stderr is the answer "none" (None); other failures are Failed."""
	done = _call(cwd, args)
	if done.returncode == 1 and not done.stderr.strip():
		return None
	if done.returncode != 0 or done.stderr.strip():
		raise Failed(_failure(args, done.stderr))
	return done.stdout.decode("utf-8", "replace").strip()


def _isAncestor(cwd, commit, of):
	done = _call(cwd, ("merge-base", "--is-ancestor", commit, of))
	if done.returncode not in (0, 1) or done.stderr.strip():
		raise Failed(_failure(("merge-base", "--is-ancestor"), done.stderr))
	return done.returncode == 0


def _path(raw):
	"""A path as text: bytes that are not UTF-8 are kept as surrogate escapes, one character per byte."""
	return raw.decode("utf-8", "surrogateescape")


def _bytesOf(path):
	return path.encode("utf-8", "surrogateescape")


def _display(path):
	"""A path for a person or a JSON field: valid UTF-8 kept, every other byte written as \\xNN."""
	return _bytesOf(path).decode("utf-8", "backslashreplace")


def _asciiText(raw):
	out = []
	for byte in raw:
		if byte == 0x5C:
			out.append("\\\\")
		elif 0x20 <= byte <= 0x7E:
			out.append(chr(byte))
		else:
			out.append(f"\\x{byte:02x}")
	return "".join(out)


def _isCommitId(text):
	return COMMIT_ID.fullmatch(text) is not None


def _ref(branch):
	return f"{REF_HEADS}{branch}"


def _branchOf(cwd):
	"""The branch checked out in cwd, by its own name; None when detached."""
	head = _probe(cwd, "symbolic-ref", "-q", "HEAD")
	if not head or not head.startswith(REF_HEADS):
		return None
	return head[len(REF_HEADS):]


def _commitOf(cwd, ref):
	"""The commit a ref names, or None when there is no such commit."""
	return _probe(cwd, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}") or None


def _parents(cwd, commit):
	return _text(cwd, "rev-list", "--parents", "-n", "1", commit).split()[1:]


def _mergeCommitOf(main, targetRef, tip):
	"""The merge commit on the target's first-parent line whose second parent is tip, newest first. A merge with three or
	more parents never counts. Git decides alone; a git failure (a target that is not a commit) is a Failed."""
	for line in _text(main, "rev-list", "--parents", "--merges", "--first-parent", targetRef).splitlines():
		parts = line.split()
		if len(parts) == 3 and parts[2] == tip:
			return parts[0]
	return None


def _mergeBase(worktree, left, right):
	base = _text(worktree, "merge-base", left, right)
	if len(base.split()) != 1:
		raise Failed(f"{left} and {right} do not have exactly one merge base")
	return base


def _names(cwd, *revs):
	"""The paths git names for revs (no rename detection), as text."""
	output = _out(cwd, "diff", "--name-only", "-z", "--no-renames", *revs)
	return [_path(name) for name in output.split(b"\0") if name]


def _ownChanges(worktree, commit):
	"""The files a commit itself changed: everything for a plain commit, and for a merge commit only what differs from
	git's automatic merge of its two parents (a hand resolution)."""
	parents = _parents(worktree, commit)
	if len(parents) < 2:
		return _names(worktree, f"{commit}^", commit)
	done = _call(worktree, ("merge-tree", "--write-tree", parents[0], parents[1]))
	lines = done.stdout.decode("utf-8", "replace").splitlines()
	tree = lines[0].strip() if lines else ""
	if done.returncode not in (0, 1) or not _isCommitId(tree):
		raise Failed(f"git merge-tree failed for {commit[:10]}: {_failure(('merge-tree',), done.stderr)}")
	return _names(worktree, tree, commit)


def _firstParentAfter(worktree, reviewed):
	"""The commits after reviewed on the first-parent line, oldest first."""
	lines = _text(worktree, "rev-list", "--first-parent", "--reverse", f"{reviewed}..HEAD").splitlines()
	return [line for line in lines if line]


# ---- path rules ----------------------------------------------------------------------------------------------------

def _globRegex(pattern):
	"""The narrow glob rule as a regular expression: * and ? stay in one segment, **/ is any number of directories
	(none included), ** elsewhere is anything; "." does not match a newline."""
	out = []
	at = 0
	while at < len(pattern):
		if pattern.startswith("**/", at):
			out.append("(?:.*/)?")
			at += 3
		elif pattern.startswith("**", at):
			out.append(".*")
			at += 2
		elif pattern[at] == "*":
			out.append("[^/]*")
			at += 1
		elif pattern[at] == "?":
			out.append("[^/]")
			at += 1
		else:
			out.append(re.escape(pattern[at]))
			at += 1
	return "".join(out)


def pathMatches(path, pattern):
	"""The narrow rule (path_matches): a glob, a pattern ending in "/" as a prefix, else the path itself or a directory
	prefix. A trailing "/" on a glob leaves it unanchored at the end: a prefix of the path that matches is enough."""
	if "*" in pattern or "?" in pattern:
		regex = _globRegex(pattern)
		if pattern.endswith("/"):
			return re.match(regex, path) is not None
		return re.fullmatch(regex, path) is not None
	if pattern.endswith("/"):
		return path.startswith(pattern)
	return path == pattern or path.startswith(pattern + "/")


def holdMatches(path, pattern):
	"""A hold pattern against a path: the driver's rule (merge_checks.isHeld, fnmatch where * and ? cross "/") or
	the narrow rule, whichever holds. Holding more than either alone, never less."""
	return merge_checks.isHeld(path, pattern) or pathMatches(path, pattern)


def excludedPath(path, patterns):
	"""Excluded for the URL scan and the language detection: the narrow rule only, so a wider match never loosens them."""
	return any(pathMatches(path, pattern) for pattern in patterns)


def isDocPath(path, docExtensions, exclude):
	"""Pure documentation: a doc extension outside the excluded paths, read with the wider hold match (a path it
	excludes is not documentation, so the exception only shrinks)."""
	return path.endswith(tuple(docExtensions)) and not any(holdMatches(path, pattern) for pattern in exclude)


# ---- the clean rule ------------------------------------------------------------------------------------------------

def _statusRecords(raw):
	"""(code, path, source) of each entry of `git status --porcelain=v1 -z` output; source is the rename's old name."""
	if not raw:
		return []
	if not raw.endswith(b"\0"):
		raise Failed("git status output doesn't end with NUL (cut short?)")
	fields = raw[:-1].split(b"\0")
	found = []
	at = 0
	while at < len(fields):
		field = fields[at]
		at += 1
		wellFormed = (len(field) >= 4 and field[2] == 0x20 and field[0] in STATUS_LETTERS
			and field[1] in STATUS_LETTERS)
		if not wellFormed:
			raise Failed(f"unexpected git status record: {_asciiText(field)}")
		code = field[:2]
		source = None
		if code[0] in RENAME_LETTERS or code[1] in RENAME_LETTERS:
			if at >= len(fields) or not fields[at]:
				raise Failed(f"git status rename record without its source: {_asciiText(field)}")
			source = fields[at]
			at += 1
		found.append((code, field[3:], source))
	return found


def _isPlaceholder(path):
	"""A sandbox placeholder: an empty read-only regular file, or a special file (device, pipe, socket). A missing path,
	a directory, a symlink or any other file is not one."""
	try:
		meta = os.lstat(path)
	except OSError:
		return False
	if stat.S_ISREG(meta.st_mode):
		return meta.st_size == 0 and (meta.st_mode & WRITE_BITS) == 0
	return not (stat.S_ISDIR(meta.st_mode) or stat.S_ISLNK(meta.st_mode))


def _listed(name, patterns):
	return any(pathMatches(name, pattern) for pattern in patterns)


def _leftovers(worktree, ignored, placeholders):
	"""The lines that make the worktree not clean ("XY path", a rename as "XY source -> path"); [] when clean. Only
	untracked entries that the config ignores or that are sandbox placeholders pass."""
	top = _out(worktree, "rev-parse", "--show-toplevel", env=NO_LOCKS)
	if len(top) < 2 or not top.endswith(b"\n"):
		raise Failed(f"unexpected git rev-parse output: {_asciiText(top)}")
	root = _path(top[:-1])
	status = _out(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", env=NO_LOCKS)
	lines = []
	for code, path, source in _statusRecords(status):
		name = _path(path)
		if code == UNTRACKED and (_listed(name, ignored) or _listed(name, placeholders)
				or _isPlaceholder(os.path.join(root, name))):
			continue
		shown = _asciiText(path) if source is None else f"{_asciiText(source)} -> {_asciiText(path)}"
		lines.append(f"{code.decode('ascii')} {shown}")
	return lines


# ---- quality file, guard file and detection ------------------------------------------------------------------------

def _committedObject(worktree, base, name):
	"""The JSON object of a file at the base, None when the base has no such file. Unreadable or not an object: Failed."""
	if not _out(worktree, "ls-tree", base, "--", name).strip():
		return None
	text = _out(worktree, "show", f"{base}:{name}").decode("utf-8", "replace")
	try:
		value = json.loads(text)
	except ValueError as error:
		raise Failed(f"{name} at the base is not valid JSON ({error})")
	if not isinstance(value, dict):
		raise Failed(f"{name} at the base is not a JSON object")
	return value


def _stringList(obj, key, name):
	value = obj.get(key)
	if value is None:
		return []
	if not isinstance(value, list):
		raise Failed(f"{name}: {key} must be a list")
	if not all(isinstance(item, str) for item in value):
		raise Failed(f"{name}: {key} must hold strings")
	return list(value)


def _listedAndOff(repo, key, name):
	"""The repo's languages: listed (an object) and turned off (false). Any other value is a Failed."""
	entries = repo.get(key)
	listed, off = set(), set()
	if entries is None:
		return listed, off
	if not isinstance(entries, dict):
		raise Failed(f"{name}: {key} must be an object")
	for lang, entry in entries.items():
		if entry is False:
			off.add(lang)
		elif isinstance(entry, dict):
			listed.add(lang)
		else:
			raise Failed(f"{name}: {key}.{lang} must be an object or false")
	return listed, off


def _detectionFiles(worktree, base):
	"""Tracked at the base, what the branch added or changed, and untracked files outside the hook state directory."""
	files = set()
	for raw in _out(worktree, "ls-tree", "-r", "-z", "--name-only", base).split(b"\0"):
		if raw:
			files.add(_path(raw))
	for raw in _out(worktree, "diff", "--name-only", "-z", "--diff-filter=AMR", base, "--").split(b"\0"):
		if raw:
			files.add(_path(raw))
	for raw in _out(worktree, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
		name = _path(raw)
		if name and name != ".hook-only" and not name.startswith(".hook-only/"):
			files.add(name)
	return files


def _detect(worktree, base, profiles, repoExclude):
	"""The languages whose profile extensions match a detection file outside the repo's exclude. The first profile
	(by name, as the Rust port ordered them) wins an extension."""
	byExtension = {}
	for name in sorted(profiles):
		if name.startswith("_"):
			continue
		profile = profiles[name]
		if not isinstance(profile, dict):
			raise Failed(f"toolchains.languages.{name} must be an object")
		for extension in _stringList(profile, "extensions", f"toolchains.languages.{name}"):
			byExtension.setdefault(extension, name)
	found = set()
	for path in _detectionFiles(worktree, base):
		lang = byExtension.get(os.path.splitext(path)[1])
		if lang is not None and not excludedPath(path, repoExclude):
			found.add(lang)
	return sorted(found)


def _quality(worktree, base):
	keys = config.driverValue("driver_local_merge_quality_keys")
	qualityFile = config.driverValue("driver_quality_config_file")
	guardFile = config.driverValue("driver_guard_paths_file")
	profiles = config.loadJson("home.json")["toolchains"]["languages"]
	file = _committedObject(worktree, base, qualityFile)
	repo = file or {}
	listed, off = _listedAndOff(repo, keys["languages"], qualityFile)
	repoExclude = _stringList(repo, keys["exclude"], qualityFile)
	detected = [lang for lang in _detect(worktree, base, profiles, repoExclude) if lang not in listed and lang not in off]
	guard = _committedObject(worktree, base, guardFile) or {}
	exclude = list(repoExclude)
	for key in config.driverValue("driver_guard_path_keys"):
		exclude.extend(_stringList(guard, key, guardFile))
	hold = merge_checks.homeHoldPaths() + _stringList(repo, keys["auto_merge_hold"], qualityFile)
	return Quality(file, detected, exclude, hold, file is not None or bool(detected))


# ---- URLs and the hand resolutions since a review -------------------------------------------------------------------

def _addedUrlsOf(path, patch, url):
	found = []
	inHunk = False
	for line in patch.split("\n"):
		inHunk = inHunk or line.startswith("@@")
		if inHunk and line.startswith("+") and url.search(line):
			found.append(f"{_display(path)}: {line[1:].strip()[:LINE_CHARS]}")
	return found


def _addedUrls(worktree, base, changed, exclude):
	""""path: text" for each added line holding a URL, in the order of changed. Docs and excluded paths are skipped."""
	pattern = config.driverValue("driver_local_merge_url_pattern")
	docExtensions = tuple(config.driverValue("driver_local_merge_doc_extensions"))
	try:
		url = re.compile(pattern, re.IGNORECASE)
	except re.error as error:
		raise Failed(f"driver_local_merge_url_pattern is not a regular expression: {error}")
	found = []
	for path in changed:
		if path.endswith(docExtensions) or excludedPath(path, exclude):
			continue
		patch = _out(worktree, "--literal-pathspecs", "diff", "-U0", "--no-color", "--no-renames", "--no-ext-diff",
			"--no-textconv", f"{base}...HEAD", "--", _bytesOf(path)).decode("utf-8", "replace")
		found.extend(_addedUrlsOf(path, patch, url))
	return found


def _since(worktree, reviewed, quality):
	"""The files changed after the reviewed commit (every commit's own changes, docs included), and the merge commits
	whose own changes are not documentation (the hand resolutions that need a merge review)."""
	docExtensions = config.driverValue("driver_local_merge_doc_extensions")
	paths, seen, handResolved = [], set(), []
	for commit in _firstParentAfter(worktree, reviewed):
		own = _ownChanges(worktree, commit)
		isMerge = len(_parents(worktree, commit)) > 1
		nonDoc = any(not isDocPath(path, docExtensions, quality.exclude) for path in own)
		if isMerge and nonDoc:
			handResolved.append(commit)
		for path in own:
			if path not in seen:
				seen.add(path)
				paths.append(path)
	return Since(paths, handResolved)


# ---- automatic merges of the main checkout ------------------------------------------------------------------------

def _stateDir(main):
	return os.path.join(main, *STATE_DIR)


def _readRecords(main):
	"""Every record of merges.jsonl as a dict. A missing file holds none ([]); an unreadable file, or a line that is not
	a JSON object, is None: the readers then answer as if nothing could be told."""
	try:
		with open(os.path.join(_stateDir(main), RECORDS), encoding="utf-8") as handle:
			text = handle.read()
	except FileNotFoundError:
		return []
	except (OSError, UnicodeDecodeError):
		return None
	records = []
	for line in text.splitlines():
		if not line.strip():
			continue
		try:
			value = json.loads(line)
		except ValueError:
			return None
		if not isinstance(value, dict):
			return None
		records.append(value)
	return records


def _appendRecord(main, record):
	os.makedirs(_stateDir(main), exist_ok=True)
	with open(os.path.join(_stateDir(main), RECORDS), "a", encoding="utf-8") as handle:
		handle.write(json.dumps(record) + "\n")


@contextmanager
def _mergeLock(main):
	"""The exclusive lock of the main checkout's merges, blocking: two merges must not both pass the "main unchanged"
	check."""
	os.makedirs(_stateDir(main), exist_ok=True)
	with open(os.path.join(_stateDir(main), LOCK), "a", encoding="utf-8") as handle:
		fcntl.flock(handle, fcntl.LOCK_EX)
		yield


def _stamp(now=None):
	"""The record's local time stamp, without an offset (wt_queue compares it with local times)."""
	return (now or datetime.datetime.now()).strftime("%Y-%m-%dT%H:%M:%S")


def _record(now, topic, branch, commit, recovered=False):
	record = {"t": _stamp(now), "topic": topic, "branch": branch, "commit": commit, "by": MERGED_BY}
	if recovered:
		record["recovered"] = True
	return record


def _intentPath(main, topic, run):
	name = INTENT.format(topic=topic, run=run)
	if "/" in name or name in (".", ".."):
		raise Failed(f"the merge intent name {name!r} is not one file name")
	return os.path.join(_stateDir(main), name)


def _readIntent(main, topic, run):
	"""The merge intent of this topic and run (written right before git merge), or None when there is none."""
	path = _intentPath(main, topic, run)
	try:
		with open(path, encoding="utf-8") as handle:
			value = json.load(handle)
	except FileNotFoundError:
		return None
	except (OSError, ValueError) as error:
		raise Failed(f"the merge intent {path} can't be read: {error}")
	if not isinstance(value, dict) or not all(isinstance(value.get(key), str)
			for key in ("branch", "base", "tip", "subject")):
		raise Failed(f"the merge intent {path} is not the one expected")
	return value


def _writeIntent(main, topic, run, intent, now):
	os.makedirs(_stateDir(main), exist_ok=True)
	with open(_intentPath(main, topic, run), "w", encoding="utf-8") as handle:
		json.dump({"topic": topic, "run": run, **intent, "written_at": _stamp(now)}, handle)


def _mergeTreeOf(main, base, tip):
	"""The tree git's merge of base and tip makes, None when it conflicts or fails."""
	done = _call(main, ("merge-tree", "--write-tree", base, tip))
	lines = done.stdout.decode("utf-8", "replace").splitlines()
	tree = lines[0].strip() if lines else ""
	return tree if done.returncode == 0 and _isCommitId(tree) else None


def _mergeProblems(worktree, main, commit, intent):
	"""Every way commit fails to be the intent's merge (provenMerge); [] when it is proven. The intent's base is the
	target head written right before git merge, so the merge commit's own parents, tip, subject and tree prove it alone."""
	base, tip = intent["base"], intent["tip"]
	problems = []
	if _parents(main, commit) != [base, tip]:
		problems.append(f"{commit[:10]}'s parents are not exactly the intent's base and tip")
	if _text(worktree, "rev-parse", "HEAD") != tip:
		problems.append("the branch moved since the intent")
	if _text(main, "log", "-1", "--format=%s", commit) != intent["subject"]:
		problems.append(f"{commit[:10]}'s subject is not the intent's")
	expected = _mergeTreeOf(main, base, tip)
	if expected is None or _text(main, "rev-parse", f"{commit}^{{tree}}") != expected:
		problems.append(f"{commit[:10]}'s content is not what merging the intent's base and tip makes")
	return problems


def _recordRecovered(worktree, main, topic, run, commit, now):
	"""The record of a merge that crashed before its record was written. Git already decided the merge; the record is
	metadata, so a merge that the intent does not prove is left unrecorded, not refused."""
	if run is None:
		return
	intent = _readIntent(main, topic, run)
	records = _readRecords(main)
	if intent is None or records is None or any(record.get("commit") == commit for record in records):
		return
	if _mergeProblems(worktree, main, commit, intent):
		return
	_appendRecord(main, _record(now, topic, intent["branch"], commit, recovered=True))


def _description(worktree):
	"""The worktree's description file as the merge message's body: "" when absent. It is opened without following a
	symlink and must be a regular file of at most hooks.auto_merge_description_max_bytes; anything else refuses."""
	name = config.driverValue("driver_local_merge_description_file")
	limit = config.loadJson("home.json")["hooks"]["auto_merge_description_max_bytes"]
	try:
		fd = os.open(os.path.join(worktree, name), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
	except FileNotFoundError:
		return ""
	except OSError as error:
		if error.errno == errno.ELOOP:
			raise Refused(f"{name} is a symlink: the merge message is never read through one; make it a regular file")
		raise Refused(f"{name} can't be read: {error.strerror}")
	try:
		if not stat.S_ISREG(os.fstat(fd).st_mode):
			raise Refused(f"{name} is not a regular file")
		with os.fdopen(fd, "rb", closefd=False) as handle:
			data = handle.read(limit + 1)
	finally:
		os.close(fd)
	if len(data) > limit:
		raise Refused(f"{name} is larger than {limit} bytes (hooks.auto_merge_description_max_bytes)")
	return data.decode("utf-8", "replace").strip()


# ---- the two operations --------------------------------------------------------------------------------------------

def _facts(worktree, main, target, reviewedHead):
	targetRef = _ref(target)
	head = _text(worktree, "rev-parse", "HEAD")
	branch = _branchOf(worktree)
	base = _mergeBase(worktree, targetRef, "HEAD")
	mainBranch = _branchOf(main)
	mainHead = _commitOf(main, targetRef)
	if mainHead is None:
		raise Failed(f"{targetRef} is not a commit of the repository")
	contained = _isAncestor(worktree, targetRef, "HEAD")
	mergeRunNeeded = not contained
	already = _mergeCommitOf(main, targetRef, head)
	ignored = config.driverValue("driver_merge_origin_ignored_dirty_patterns")
	placeholders = config.driverValue("driver_local_merge_placeholder_files")
	leftovers = _leftovers(worktree, ignored, placeholders)
	changed = _names(worktree, f"{base}...HEAD")
	quality = _quality(worktree, base)
	held = [path for path in changed if any(holdMatches(path, pattern) for pattern in quality.hold)]
	added = _addedUrls(worktree, base, changed, quality.exclude)
	heldBlobs = {_display(path): _probe(worktree, "rev-parse", "-q", "--verify", f"HEAD:{path}") or "" for path in held}
	since = _since(worktree, reviewedHead, quality) if reviewedHead is not None else None
	return {
		"status": "ok",
		"target": target,
		"head": head,
		"branch": branch,
		"base": base,
		"main_branch": mainBranch,
		"main_head": mainHead,
		"target_contained": contained,
		"merge_run_needed": mergeRunNeeded,
		"already_merged": None if already is None else {"target": target, "commit": already},
		"worktree_clean": not leftovers,
		"leftovers": leftovers,
		"changed_paths": [_display(path) for path in changed],
		"held_paths": [_display(path) for path in held],
		"held_blobs": heldBlobs,
		"added_urls": added,
		"quality_file": quality.file,
		"detected_languages": quality.detected,
		"gate_present": quality.gatePresent,
		"exclude": quality.exclude,
		"auto_merge_hold": quality.hold,
		"reviewed_head": reviewedHead,
		"changed_since_review": None if since is None else [_display(path) for path in since.paths],
		"hand_resolved_merges": None if since is None else since.handResolved,
	}


def _checkedTargetBase(main, target, targetRef, topic, run, expectedBase):
	if _branchOf(main) != target:
		raise Refused(f"the main checkout is not on {target}")
	base = _commitOf(main, targetRef)
	if base is None:
		raise Failed(f"{targetRef} is not a commit")
	if expectedBase is not None and base != expectedBase:
		raise Refused(f"{target} moved since the Epic approved this task")
	intent = _readIntent(main, topic, run) if run is not None else None
	if intent is not None and base != intent["base"]:
		raise Failed(f"{target} moved past this run's merge intent and the merge can't be proven: {intent['base'][:10]} "
			f"-> {base[:10]}; check {target} (`git log -3 {target}`), then merge with a new run")
	return base


def _merge(worktree, main, target, head, topic, run, now, expectedBase=None):
	if not _isCommitId(head):
		raise Failed(f"--head is not a full commit id: {head}")
	if not topic:
		raise Failed("no topic name for the merge record")
	with _mergeLock(main):
		targetRef = _ref(target)
		branch = _branchOf(worktree)
		already = _mergeCommitOf(main, targetRef, head)
		if already is not None:
			_recordRecovered(worktree, main, topic, run, already, now)
			return Merged(already, True, branch)
		current = _text(worktree, "rev-parse", "HEAD")
		if current != head:
			raise Refused(f"the branch moved since it was checked ({head[:10]} -> {current[:10]}): the checks ran on "
				"another commit, so a new run is needed")
		if branch is None:
			raise Refused("the worktree is on no branch")
		base = _checkedTargetBase(main, target, targetRef, topic, run, expectedBase)
		body = _description(worktree)
		subject = config.driverValue("driver_local_merge_subject").replace("{branch}", branch)
		if "\0" in subject or "\0" in body:
			raise Refused("the merge message holds a NUL byte, which a command line can't carry")
		if run is not None:
			_writeIntent(main, topic, run, {"branch": branch, "base": base, "tip": head, "subject": subject,
				"by": MERGED_BY}, now)
		args = ["merge", "--no-ff", "--no-edit", "-m", subject]
		if body:
			args += ["-m", body]
		args.append(head)
		done = _call(main, args)
		if done.returncode != 0:
			_call(main, ("merge", "--abort"))
			reason = _firstLine(done.stderr) or _firstLine(done.stdout)
			raise Refused(f"git merge failed: {reason[:ERROR_TEXT_CHARS]}")
		commit = _text(main, "rev-parse", "HEAD")
		if _parents(main, commit) != [base, head]:
			raise Failed(f"{target} now holds {commit[:10]}, whose parents are not exactly the checked base and tip "
				f"({base[:10]}, {head[:10]}); check {target} (`git log -3 {target}`) before anything else")
		_appendRecord(main, _record(now, topic, branch, commit))
		return Merged(commit, False, branch)


def runFacts(worktree, main, target, reviewedHead=None):
	"""merge-gate facts as a Run. worktree is the topic's checkout, main the main checkout, target the target branch,
	reviewedHead the commit the last full review approved (None when there is none)."""
	codes = config.exitCodeMap("driver_merge_gate_exit_codes")
	try:
		body = _facts(worktree, main, target, reviewedHead)
	except Failed as error:
		return Run(codes["error"], json.dumps({"status": "error", "reason": str(error)}), "")
	return Run(codes["done"], json.dumps(body), "")


def runMerge(worktree, main, target, head, topic, run=None, now=None, *, expectedBase=None):
	"""merge-gate merge as a Run. head is the commit the checks ran on and the one merged; run (the driver's run id)
	names the merge intent that proves a merge which crashed before its record was written. now (a datetime) is the
	record's time; None is the current local time."""
	codes = config.exitCodeMap("driver_merge_gate_exit_codes")
	try:
		merged = _merge(worktree, main, target, head, topic, run, now, expectedBase)
	except Refused as error:
		return Run(codes["refused"], json.dumps({"status": "refused", "reason": str(error)}), "")
	except Failed as error:
		return Run(codes["error"], json.dumps({"status": "error", "reason": str(error)}), "")
	body = {"status": "merged", "already": merged.already, "commit": merged.commit, "target": target,
		"branch": merged.branch}
	return Run(codes["done"], json.dumps(body), "")
