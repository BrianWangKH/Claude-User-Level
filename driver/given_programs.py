"""The built programs of this home in the copies the gates run a project's tests in.

Such a copy comes from git objects (tested_content.exported, the red check's base), so it has no built program, and a home's code
that starts a sandbox through coverage-gate could only fail there. The driver puts its own build in: the programs the setting
driver_tested_content_programs names, each where a home in the copy looks for it. The homes are those of the base
(environment_config.programsOf), as in the environment tests. A repository that is no home gets nothing.

- It is there only while a scanner that runs tests runs (giving), so the static and security checks never see it. The change, the
  tree and the commit are read from git, which must ignore the place: else the program would count as the topic's change.
- The tests can't write it. The gates' sandboxes mount the entries of gate_sandbox.protect read-only over a writable tree, in
  every copy a mutation slot makes too. A place that is not among them is an error (checkProtected). A mount does not hold the names
  of the directories above it, so the file is compared after the run as well.
- A file, directory or symlink of the topic's own in the way is an error, and so is a program that is not built.
- It is never built from the topic. When the topic changes its sources the run goes on, and the result says that the build is
  older than these files (olderSources): a refusal would keep every such topic from ever passing. The red check does not say it: it
  runs on the base.

giving() is the one way in for a scanner, placed() for a caller that makes its own copy (red_check).
"""

import contextlib
import copy
import os
import shutil
import stat

from driver import (
	config,
	environment_cases,
	environment_config,
	environment_sandbox,
	git,
)
from driver.environment_config import EnvironmentFault

SETTING = "driver_tested_content_programs"
MODE = 0o555
SKIPPED = "skipped"  # a scanner's status when no test ran


def programsAt(files):
	"""The Programs a copy gets when the base has files (paths from its root)."""
	names = config.driverValue(SETTING)
	if not environment_config.arePrograms(names):
		raise EnvironmentFault(f"{SETTING} is not a list of names of toolchains.gate_binaries")
	return environment_config.programsOf(names, files)


def checkProtected(programs):
	protected = environment_config.homeSection("gate_sandbox")["protect"]
	for program in programs:
		if not any(program.place == entry or program.place.startswith(entry + "/") for entry in protected):
			raise EnvironmentFault(f"the gates' sandbox does not hold {program.place} read-only, where the driver puts the built "
				f"{program.name}: add the path to gate_sandbox.protect of the home")


def hashAt(directory, place):
	"""The hash of the file at place in directory, None when it is no regular file there or a symlink leads to it."""
	path = os.path.join(directory, place)
	if os.path.realpath(path) != os.path.join(os.path.realpath(directory), place) or not os.path.lexists(path):
		return None
	return environment_sandbox.hashOf(path) if stat.S_ISREG(os.lstat(path).st_mode) else None


def put(directory, program):
	"""Copies the home's build to its place. The directories it made, the innermost first."""
	source, target = environment_sandbox.builtPath(program.name), os.path.join(directory, program.place)
	made, folder = [], os.path.dirname(target)
	while not os.path.isdir(folder):
		made.append(folder)
		folder = os.path.dirname(folder)
	os.makedirs(os.path.dirname(target), exist_ok=True)
	shutil.copyfile(source, target)
	os.chmod(target, MODE)
	return made


@contextlib.contextmanager
def placed(directory, programs):
	"""For the block, the programs at their places in directory. An EnvironmentFault when one can't be put there, or is another
	after the block. Then, or when the block raises, nothing is removed: the caller drops the whole copy, and a path the tests
	changed could lead out of it."""
	checkProtected(programs)
	environment_sandbox.checkFree(programs, directory, "the content to test")
	made, hashes = [], {}
	try:
		for program in programs:
			made += put(directory, program)
			hashes[program.place] = hashAt(directory, program.place)
	except OSError as error:
		raise EnvironmentFault(f"the built programs can't be put into the copy: {error}") from error
	yield
	altered = [place for place, before in hashes.items() if hashAt(directory, place) != before]
	if altered:
		raise EnvironmentFault(f"{', '.join(altered)}, which the driver put there, changed during the run: the run is no result")
	for place in hashes:
		os.remove(os.path.join(directory, place))
	for folder in made:
		with contextlib.suppress(OSError):  # the tests left a file of their own beside the program
			os.rmdir(folder)


def baseOf(export, baseRef):
	"""What the topic's change is compared with: its base, or the target's commit while the merge of it is in progress."""
	merging = git.run(export, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", text=True)
	return merging.stdout.strip() if merging.returncode == 0 else git.baseCommit(export, baseRef)


def checkIgnored(export, programs):
	places = [program.place for program in programs]
	listed = git.git(export, "ls-files", "--others", "--exclude-standard", "-z", "--", *places) if places else ""
	if listed:
		raise EnvironmentFault(f"git does not ignore {', '.join(filter(None, listed.split(chr(0))))}, where the driver puts a built "
			"program: it would count as a change of the topic. Add the path to .gitignore")


def olderSources(export, base, programs):
	"""The files of the programs' sources that the content of export has otherwise than base: the home's build is older."""
	if not programs:
		return ()
	changed = git.git(export, "diff", "--name-only", "--no-renames", "-z", base, "--").split("\0")
	added = [item["path"] for item in git.changedFiles(export) if item["status"] == "?"]
	try:
		return tuple(environment_cases.changedSources(programs, environment_cases.Tree(export, base), {*changed, *added} - {""}))
	except ValueError as error:
		raise EnvironmentFault(f"the sources of the built programs can't be read at {base}: {error}") from error


def noted(result, older):
	"""result with the older sources, in its text too when tests ran."""
	if not older or result.status == SKIPPED:
		return result
	note = config.driverValue("driver_tested_content_older_programs_text").format(files=", ".join(older))
	fields = {"message": "\n".join(text for text in (result.message, note) if text), "olderSources": older}
	if hasattr(result, "_replace"):
		return result._replace(**fields)
	result = copy.copy(result)
	vars(result).update(fields)
	return result


def giving(scanner, failure, baseRef=None):
	"""scanner(cwd, ...), which runs tests in the export cwd (tested_content.py), with the built programs in it. failure(message): the
	scanner's own error result, returned when they can't be given."""
	def scan(cwd, *args):
		base = baseOf(cwd, baseRef)
		try:
			programs = programsAt(environment_config.filesAt(cwd, base))
			older = olderSources(cwd, base, programs)
			with placed(cwd, programs):
				checkIgnored(cwd, programs)
				result = scanner(cwd, *args)
		except EnvironmentFault as error:
			return failure(str(error))
		return noted(result, older)

	return scan
