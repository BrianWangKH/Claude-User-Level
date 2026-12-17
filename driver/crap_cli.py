"""The CRAP command: judges the changed code from a static facts file and a coverage report, and prints one JSON report.

Run as `python3 <home>/driver/crap_cli.py --repo DIR --facts FILE --coverage FILE [--missing PATH]... [--derives-targets]
[--hint TEXT]`. The judgement is crap_gate.judgeCrap (the rules are its module doc); the limits are crap_gate.limitsOf
(home.json quality, with the repo's quality file at the base commit laid over it). This module only reads the arguments,
calls those two, and prints the report:

	{"gate": "crap", "status": "pass" | "block" | "error", "findings": [...], "problems": [...], "note": "..."}

The exit code comes from driver_crap_exit_codes: 0 pass, 1 block, 2 error. A usage error, an unreadable input, a limit
that cannot be read and a git failure are all errors (exit 2 with a report): nothing here passes on an error.
The facts file comes from the lint-gate own check (`--facts`), the report from the coverage-gate binary (`--out`).
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))  # the home root: the driver package

from driver import config, crap_gate, git  # noqa: E402

NAME = "crap"
FINDINGS_HEADER = "crap-gate findings:"


class UsageError(Exception):
	"""The command line is wrong. Reported as an error, the same as every other problem."""


class _Parser(argparse.ArgumentParser):
	def error(self, message):
		raise UsageError(message)


def parseArgs(argv):
	parser = _Parser(prog=NAME, add_help=False)
	parser.add_argument("--repo", required=True)
	parser.add_argument("--facts", required=True)
	parser.add_argument("--coverage", required=True)
	parser.add_argument("--missing", action="append", default=[])
	parser.add_argument("--derives-targets", action="store_true")
	parser.add_argument("--hint", default="")
	return parser.parse_args(argv)


def findingLines(message):
	"""The finding lines of a block message (the header line removed)."""
	lines = message.splitlines()
	if lines and lines[0] == FINDINGS_HEADER:
		lines = lines[1:]
	return lines


def report(status, findings=(), problems=(), note=""):
	return {"gate": NAME, "status": status, "findings": list(findings), "problems": list(problems), "note": note}


def judge(args):
	"""The report dict for the parsed arguments (crap_gate.judgeCrap over the limits of the repo)."""
	ccnMax, crapMax, markerMax = crap_gate.limitsOf(args.repo)
	result = crap_gate.judgeCrap(args.facts, args.coverage, ccnMax, crapMax, markerMax, missing=args.missing,
		derivesTargets=args.derives_targets, commandHint=args.hint)
	if result.status == crap_gate.BLOCK:
		return report(crap_gate.BLOCK, findingLines(result.message), note=result.note)
	if result.status == crap_gate.ERROR:
		return report("error", problems=[result.message], note=result.note)
	return report(crap_gate.PASS, note=result.note)


def execute(argv):
	"""(exit code, report) for the command line argv (without the program name)."""
	codes = config.exitCodeMap("driver_crap_exit_codes")
	try:
		args = parseArgs(argv)
		result = judge(args)
	except UsageError as error:
		return codes["error"], report("error", problems=[f"crap: {error}"])
	except (crap_gate.LimitsError, git.GitError) as error:
		return codes["error"], report("error", problems=[f"crap: limits: {error}"])
	code = {"pass": codes["pass"], "block": codes["block"], "error": codes["error"]}[result["status"]]
	return code, result


def main(argv):
	code, result = execute(argv)
	print(json.dumps(result, sort_keys=True))
	return code


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
