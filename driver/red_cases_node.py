"""The node that finds the test cases of a qa round for the red check, in the language the repository chooses (topic_language.py):
red_cases.changedCases for pytest, red_language.changedCases for another one.

It writes red_check_files and red_check_cases; an empty case list is left for the graph to send to the flow judge, never a silent
pass. A language that has no check gives red_check_skipped, the warning.
Not in red_cases.py: red_check needs that module (over given_programs and environment_cases), and red_language needs red_check.
"""

from driver import config, git, red_cases, red_check, red_language, topic_language


def casesOfTopic(cwd, base, files, guard):
	"""red_cases.changedCases, or red_language's in a repository whose tests are not pytest's."""
	language = topic_language.languageAt(cwd, base)
	if red_language.isPytest(language):
		return red_cases.changedCases(cwd, language.profile.get("extensions", []), guard)
	changed = red_cases.changedPaths(cwd, red_language.settingsOf(language)["extensions"], guard)
	hunks = {path: None if isNew else red_cases.hunksOf(cwd, path) for path, isNew in changed.items()}
	return red_language.changedCases(cwd, base, files, language, hunks)


def redCasesNode(baseRef=None):
	"""The red-cases node kind: writes red_check_files (red_cases.topicTestFiles, against the base the red-check node uses) and
	red_check_cases (casesOfTopic). No case is written as an empty list with the text in message; a read or parse error is the
	same (the graph sends both to the flow judge). red_check_skipped is the warning of a language that has no check."""
	def node(state):
		cwd = state["cwd"]
		try:
			base = git.baseCommit(cwd, baseRef)
			guard = red_cases.testGuard(cwd, base)
			files = red_cases.topicTestFiles(cwd, base, guard)
			cases = casesOfTopic(cwd, base, files, guard)
		except red_language.Skipped as skipped:
			return {"red_check_files": [], "red_check_cases": [], "message": "", "red_check_skipped": str(skipped)}
		except (OSError, SyntaxError, ValueError, git.GitError, red_check.RedError) as error:
			text = f"{config.driverValue('driver_red_check_error_prefix')}cannot read qa's test cases: {error}"
			return {"red_check_files": [], "red_check_cases": [], "message": text}
		if not cases:
			text = config.driverValue("driver_red_check_no_new_cases_text")
			return {"red_check_files": files, "red_check_cases": [], "message": text}
		return {"red_check_files": files, "red_check_cases": cases, "message": ""}

	return node
