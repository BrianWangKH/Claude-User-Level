"""The local merge checks of the driver: the nine conditions a branch must meet before the local merge node merges it.

The graph enforces role guard decisions before reaching the merge node. Every merge check is a pure
function over the state (a dict): it reads only the keys listed below and decides from them, with no git and no file.
A missing or malformed fact fails its check (fail closed). checkResults lists every check with its verdict and reason;
failedChecks keeps the failed ones; mergeRoute is the graph's route: "merge" when every check passes, else "refuse".

State keys read, from the graph (set by the run and the other nodes):
  checked_head         the branch's commit the suite, the checks, the reviewer and the real-data steps ran on
  review_outcome       code_reviewer_node's outcome: "approved", "findings", "error", or absent
  review_head          the commit the last full APPROVE covered; absent or None when there is none
  tests_passed         True when every language's suite and checks passed on checked_head
  verify_planned       True or False: the topic's plan has real-data checks (plans/verify)
  verify_outcome       the real-data step's outcome: "pass" passes, anything else fails
  verifier_planned     True or False: the plan's verify spec has a verifier section
  verifier_outcome     the verifier step's outcome: "pass" passes, anything else fails
State keys read, from the facts node (local_merge_node.gatherFacts, git through the injected runner):
  head, target, main_branch, target_contained, worktree_dirty, changed_paths, changed_since_review,
  held_paths, added_urls, quality_config (the repo's quality file at the base commit, a dict or None),
  environment_required ({kind: the approval request of head}, {} when no test needs an environment), environment_records
  ({kind: its record or None}), environment_base (the commit both are for)
State key read, from the person's answer (the decision node): environment_approval ({kind: approval})

Not expressed from state, so not checked here: the "merge run needed" answer for a
main that moved only by earlier automatic merges, and the "fix run" answer for a real-data or verifier failure. Both
are refusals here; a person or a later graph step decides what follows.
"""

import fnmatch
import re
from typing import NamedTuple

from driver import config, environment_record, topic_language, verification_modes

DOC_EXTENSIONS = tuple(config.driverValue("driver_local_merge_doc_extensions"))
URL = re.compile(config.driverValue("driver_local_merge_url_pattern"), re.IGNORECASE)
ROUTE_MERGE = "merge"
ROUTE_REFUSE = "refuse"
HOLD_CHECK = "held_paths_and_urls"  # check 5: the person-review hold (held paths and added URLs)
PERSON_REVIEW_KEY = "person_review_lifted"  # the held content the person approved (personReviewOf): check 5 passes while it is the same


class CheckResult(NamedTuple):
	name: str
	ok: bool
	why: str  # "" when ok; the reason the check failed otherwise


def qualityKeys():
	return config.driverValue("driver_local_merge_quality_keys")


def homeHoldPaths():
	return list(config.loadJson("home.json")["auto_merge_hold"]["paths"])


def isHeld(path, pattern):
	"""One hold or exclude pattern against a changed path: "dir/" is a prefix; an exact path or a directory prefix
	without the slash; a glob (* and ? match across "/", as fnmatch does); "**/name" also matches the name at the root."""
	if pattern.endswith("/"):
		return path.startswith(pattern)
	if path == pattern or path.startswith(pattern + "/") or fnmatch.fnmatchcase(path, pattern):
		return True
	if pattern.startswith("**/"):
		rest = pattern[3:]
		return fnmatch.fnmatchcase(path, rest) or fnmatch.fnmatchcase(path, "*/" + rest)
	return False


def _listOfStrings(value):
	return value if isinstance(value, list) and all(isinstance(item, str) for item in value) else None


def excludesOf(quality):
	"""The quality file's exclude patterns (test paths and other non-source paths); [] when the key is absent; None when
	the quality file or the key is malformed."""
	if not isinstance(quality, dict):
		return None
	return _listOfStrings(quality.get(qualityKeys()["exclude"], []))


def holdPatternsOf(quality):
	"""The home's auto_merge_hold paths plus the repo's, or None when the repo's value is malformed."""
	if not isinstance(quality, dict):
		return None
	repo = _listOfStrings(quality.get(qualityKeys()["auto_merge_hold"], []))
	return None if repo is None else homeHoldPaths() + repo


def isDocPath(path, excludes):
	"""Pure documentation: a doc extension outside the excluded (test) paths."""
	return path.endswith(DOC_EXTENSIONS) and not any(isHeld(path, pattern) for pattern in excludes)


def urlScanPaths(paths, excludes):
	"""The paths whose added lines are scanned for URLs: not docs and not excluded."""
	return [p for p in paths if not p.endswith(DOC_EXTENSIONS) and not any(isHeld(p, pattern) for pattern in excludes)]


def urlLinesOf(path, patch):
	"""The added lines of one file's zero-context diff that hold a URL, as "path: text".
	The header lines before the first hunk are skipped, so "+++ b/name" is never read as content."""
	found = []
	inHunk = False
	for line in patch.splitlines():
		inHunk = inHunk or line.startswith("@@")
		if inHunk and line.startswith("+") and URL.search(line):
			found.append(f"{path}: {line[1:].strip()[:120]}")
	return found


def _fail(name, why):
	return CheckResult(name, False, why)


def _pass(name):
	return CheckResult(name, True, "")


def languagesOf(quality):
	"""Return enabled languages. A disabled run language is an error even when selected by default."""
	try:
		languages = topic_language.entriesIn(quality)
	except topic_language.LanguageError as error:
		return None, str(error)
	if not isinstance(languages, dict) or not languages:
		return None, "the quality gates define no language"
	default = config.driverValue("driver_minor_fix_coverage_language")
	if config.driverValue("driver_topic_language_key") not in quality and languages.get(default) is False:
		return None, f"the run language {default} is disabled"
	enabled = {name: body for name, body in languages.items() if body is not False}
	return (enabled, "") if enabled else (None, "the quality gates disable every language")


def checkQualityGates(state):
	"""Check 2 requires a test command for every enabled language and valid exclude and auto_merge_hold lists.
	An explicitly selected language may inherit its command from the home profile."""
	name = "quality_gates"
	quality = state.get("quality_config")
	if not isinstance(quality, dict):
		return _fail(name, f"no usable quality gates ({config.driverValue('driver_quality_config_file')} at the base)")
	keys = qualityKeys()
	languages, problem = languagesOf(quality)
	if problem:
		return _fail(name, problem)
	for language, body in sorted(languages.items()):
		test = body.get(keys["test"]) if isinstance(body, dict) else None
		if _listOfStrings(test) is None or not test:
			return _fail(name, f"the {language} language has no test command")
	if excludesOf(quality) is None or holdPatternsOf(quality) is None:
		return _fail(name, "the quality gates' exclude or auto_merge_hold list is malformed")
	return _pass(name)


def checkMainOnTarget(state):
	"""Check 3: the main checkout is on the topic target."""
	name = "main_on_target"
	target = state.get("target")
	if not target:
		return _fail(name, "no target branch is recorded for the topic")
	if state.get("main_branch") != target:
		return _fail(name, f"the main checkout is on {state.get('main_branch') or 'no branch'}, not {target}")
	return _pass(name)


def checkBranchContainsTargetAndClean(state):
	"""Check 4: the branch already contains its recorded target, and the worktree is clean (nothing uncommitted apart from
	the description file and the driver's own state)."""
	name = "branch_contains_target_and_clean"
	target = state.get("target") or "the target"
	if state.get("target_contained") is not True:
		return _fail(name, f"the branch doesn't contain {target}: a merge is needed first")
	dirty = state.get("worktree_dirty")
	if not isinstance(dirty, list):
		return _fail(name, "the worktree's changes are not known")
	if dirty:
		return _fail(name, "the worktree isn't clean: " + "; ".join(str(p) for p in dirty[:5]))
	return _pass(name)


def checkHeldPathsAndUrls(state):
	"""Check 5: no changed path a person must review (auto_merge_hold), and no URL in an added line of a changed source
	file (docs and test paths left out)."""
	name = HOLD_CHECK
	approved = state.get(PERSON_REVIEW_KEY)
	if approved and approved == personReviewOf(state):  # the person's review is the hold's approval: only this check is lifted
		return _pass(name)
	held = state.get("held_paths")
	urls = state.get("added_urls")
	if not isinstance(held, list) or not isinstance(urls, list):
		return _fail(name, "the changed paths or the added lines are not known")
	if held:
		return _fail(name, "a person must review these paths: " + ", ".join(str(p) for p in held[:10]))
	if urls:
		return _fail(name, "new URLs in source code: " + "; ".join(str(u) for u in urls[:5]))
	return _pass(name)


def checkReview(state):
	"""Check 6: the last full code-reviewer verdict is APPROVE and nothing that is not documentation changed after the
	approved commit. Exception: a branch with no full verdict at all whose every change is documentation (docs topics
	get no reviewer)."""
	name = "review"
	excludes = excludesOf(state.get("quality_config"))
	if excludes is None:
		return _fail(name, "the quality gates' exclude list is malformed")
	changed = state.get("changed_paths")
	if not isinstance(changed, list):
		return _fail(name, "the changed paths are not known")
	outcome = state.get("review_outcome")
	reviewHead = state.get("review_head")
	if outcome is None and not reviewHead:
		if changed and all(isDocPath(p, excludes) for p in changed):
			return _pass(name)
		return _fail(name, "no code-reviewer verdict is recorded and the branch changes more than documentation")
	mayMerge = ("approved", config.driverValue("driver_review_overruled_outcome"))  # an overruled findings review: the flow judge's
	if outcome not in mayMerge or not reviewHead:
		return _fail(name, f"the code reviewer's last verdict is not APPROVE ({outcome or 'none'})")
	since = state.get("changed_since_review")
	if not isinstance(since, list):
		return _fail(name, "the changes after the approved commit are not known")
	nonDoc = [p for p in since if not isDocPath(p, excludes)]
	if nonDoc:
		return _fail(name, f"changed after the approved commit {reviewHead[:10]}: " + ", ".join(nonDoc[:5]))
	return _pass(name)


def checkTests(state):
	"""Check 7: every language's test and checks passed on the commit the merge will merge, and that commit is still the
	branch's head."""
	name = "tests_and_checks"
	if state.get("tests_passed") is not True:
		return _fail(name, "the test suite or the checks did not pass on the branch")
	checked = state.get("checked_head")
	if not checked or checked != state.get("head"):
		return _fail(name, f"the branch moved since the checks ran ({str(checked)[:10]} -> {str(state.get('head'))[:10]})")
	return _pass(name)


def _plannedCheck(name, state, plannedKey, outcomeKey, label):
	planned = state.get(plannedKey)
	if not isinstance(planned, bool):
		return _fail(name, f"whether the {label} are planned is not known")
	if not planned:
		return _pass(name)
	outcome = state.get(outcomeKey)
	if outcome != "pass":
		return _fail(name, f"the {label} did not pass ({outcome or 'no result'})")
	return _pass(name)


def checkRealData(state):
	"""Check 8: when the plan has real-data checks, their step passed."""
	return _plannedCheck("real_data", state, "verify_planned", "verify_outcome", "real-data checks")


def checkVerifier(state):
	"""Check 9: when the plan's verify spec has a verifier section, the verifier passed the branch."""
	return _plannedCheck("verifier", state, "verifier_planned", "verifier_outcome", "verifier")


def checkEnvironment(state):
	"""Check 10: every test that needs an environment is approved as it is now, and a run of this exact head on this base gave
	each case what its approved mode wants. A marked test the topic takes out needs the approval alone. A person's review of held paths does not lift it."""
	name = "environment_tests"
	required = state.get("environment_required")
	if not all(isinstance(value, dict) for value in (required, state.get("environment_records"))) or not state.get("environment_base"):
		return _fail(name, "whether tests need an environment is not known")
	if required and state.get("checked_head") != (state.get("head") or "unknown"):
		return _fail(name, "the environment tests did not run on the checked head")
	problems = [f"{kind}: {problem}" for kind, request in sorted(required.items()) if (problem := _environmentProblem(state, kind, request))]
	return _fail(name, problems[0]) if problems else _pass(name)


def _environmentProblem(state, kind, request):
	"""Why the approval or the record of one kind does not hold for the state's head, "" when both do."""
	approval = (state.get("environment_approval") or {}).get(kind)
	problem = verification_modes.approvalProblem(approval, request)
	if problem or not environment_record.needsRun(request):
		return problem
	standing = environment_record.standingOf(state["environment_records"].get(kind), request, approval, state["environment_base"], state["head"])
	return "" if standing.state == environment_record.PASS else "; ".join(standing.problems[:5]) or "the record does not hold"


CHECKS = (checkQualityGates, checkMainOnTarget, checkBranchContainsTargetAndClean,
	checkHeldPathsAndUrls, checkReview, checkTests, checkRealData, checkVerifier, checkEnvironment)


def checkResults(state):
	"""Every check's CheckResult, in evaluation order."""
	return [check(state) for check in CHECKS]


def failedChecks(state):
	return [result for result in checkResults(state) if not result.ok]


def mergeRoute(state):
	"""The graph's route: "merge" when all nine checks pass, else "refuse"."""
	return ROUTE_REFUSE if failedChecks(state) else ROUTE_MERGE


def personReviewOf(state):
	"""What a person reviews at a held merge: the held paths with the blob each has at HEAD, and the added URLs. An approval
	covers exactly this; a change to any of it (a role's commit, a merge that changed a held file) holds again."""
	return {"held_paths": sorted(state.get("held_paths") or []), "added_urls": sorted(state.get("added_urls") or []),
		"held_blobs": dict(state.get("held_blobs") or {})}


def holdOnly(state):
	"""True when check 5 (the person-review hold) is the only failed check: the refusal is one a person's approval can lift."""
	return [result.name for result in failedChecks(state)] == [HOLD_CHECK]


def refusalText(results):
	"""The failed checks as one line: "name: why; name: why"."""
	return "; ".join(f"{result.name}: {result.why}" for result in results)
