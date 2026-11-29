"""The one evaluation of the static rules over a change: the shape rules per changed file (qg_shape.fileFindings) and the
diff rules (qg_shape.DIFF_RULES) over the whole change. gates/static-gate.py calls it with readers of the working tree,
tools/rule-replay.py with readers of a commit (git show); an entry point can't be imported (hooks/RULES.md H1), so the
evaluation lives here and the two callers differ only in where the texts come from.

evaluate(run, context, readText, readBase, tick=None) adds to run["findings"], run["wmc"] and run["class_wmc"] and fills context["texts"];
context = {texts, changes ({language: {path: changed lines}}), base, limits, langs, root, exclude; optional
language_limits ({language: limits that replace run["limits"]'s keys for that language's files: an unmeasured language's
CCN limit) and language_notes ({language: text appended to that language's ccn findings: why its limit is what it is})}, the shape the diff
rules take (the base and root are the callers' facts, the rules read the root's files as the corpus). readText(path)
is a changed file's text now, readBase(path) its text on the base (None when it has none). tick is called before each
file and may raise (the gate's deadline: a run cut short keeps what it found, in run).
"""
import qg_common
import qg_shape


def sourceChanges(changed, config, langs, present):
	"""{language: {path: changed lines}} of changed ({path: lines}): the files with a syntax profile, not excluded by the
	repo (config "exclude"), not switched off (config "languages"), and present(path) (the file exists where the caller
	reads it)."""
	_, off = qg_common.repoLanguages(config.get("languages"))
	exclude = config.get("exclude") or []
	out = {}
	for path, lines in changed.items():
		lang = qg_shape.languageOf(path, langs)
		if lang and lang not in off and not qg_common.isExcluded(path, exclude) and present(path):
			out.setdefault(lang, {})[path] = lines
	return out


def languageFindings(lang, files, run, context, readers, tick):
	"""Measure the changed files of one language: their findings (a ccn finding with the language's note), added to run along
	with the files' WMC."""
	limits = {**run["limits"], **(context.get("language_limits") or {}).get(lang, {})}
	note, (readText, readBase) = (context.get("language_notes") or {}).get(lang, ""), readers
	for path, lines in files.items():
		if tick is not None:
			tick()
		text = context["texts"][path] = readText(path)
		found, total, classes = qg_shape.fileFindings(path, text, readBase(path), lines, context["langs"][lang], limits)
		run["findings"] += [{**f, "text": f["text"] + note} if f["rule"] == "ccn" else f for f in found]
		if total is not None:
			run["wmc"][path] = total
			run.setdefault("class_wmc", {})[path] = classes


def evaluate(run, context, readText, readBase, tick=None):
	"""Measure every changed file of context["changes"], then run the diff rules; the results are added to run in place."""
	for lang, files in context["changes"].items():
		languageFindings(lang, files, run, context, (readText, readBase), tick)
	for rule in qg_shape.DIFF_RULES:
		run["findings"] += rule(context)
