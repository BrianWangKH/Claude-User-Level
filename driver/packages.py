"""The project's installed packages, for the gates that run its tests.

A gate tests an export of what the commit holds, and the red check a copy of the base commit: neither has what git ignores,
so neither has the packages a test runner comes from (node_modules). A language profile names them:
- package_dirs: directories relative to the repository's root, copied from the main checkout, the one a person installs
  packages in and no role can write. A topic's worktree is never the source: a role could change the runner there. For the same
  reason a topic that adds, changes or removes anything in a directory of that name, at any depth, is a PackagesMissing: its
  own packages never judge it. Packages the base commit itself holds are used as they are.
  Their last part must be one of driver_package_dir_names (home.json): a repository's settings cannot bring any other directory
  git ignores (secrets, local settings) into the sandbox.
- package_files: files that must be there afterwards (the test runner). One that is missing is a PackagesMissing that says to
  install the packages: a runner that is not there must never look like a failed test.
They are copied, not linked or mounted: the sandbox gets no path of its own from a repository's settings, and tests that write
into them change the copy only.
"""

import os
import shutil

from driver import config, git


class PackagesMissing(Exception):
	"""The packages a language's tests need are not installed, or cannot be used; the message says what to do."""


def _insideName(value, hidden):
	parts = value.split("/") if isinstance(value, str) else []
	return bool(parts) and not os.path.isabs(value) and not {"", ".", ".."} & set(parts) and parts[0] not in hidden


def namesOf(language, key):
	"""The profile's list of paths under key; a path that leaves the repository or names its git, state or plan directories
	(gate_sandbox protect and hide_inside) is refused."""
	names = language.profile.get(key) or []
	sandbox = config.loadJson("home.json")["gate_sandbox"]
	hidden = {entry.split("/")[0] for entry in [*sandbox["protect"], *sandbox["hide_inside"]]}
	if not isinstance(names, list) or not all(_insideName(name, hidden) for name in names):
		raise PackagesMissing(f"languages.{language.name}.{key} must be a list of paths inside the repository, got {names!r}")
	return names


def packageDirs(language):
	names, known = namesOf(language, "package_dirs"), config.driverValue("driver_package_dir_names")
	other = [name for name in names if os.path.basename(name) not in known]
	if other:
		raise PackagesMissing(f"languages.{language.name}.package_dirs names {', '.join(other)}, which is no directory of installed "
			f"packages: its last part must be one of {', '.join(known)} (driver_package_dir_names in the home's config)")
	return names


def refuseTopics(names, changed):
	"""An error when one of changed, the paths the topic changes, is in a directory named like one of names."""
	kinds = {os.path.basename(name) for name in names}
	found = [path for path in changed if kinds & set(path.split("/"))]
	if found:
		raise PackagesMissing(f"the topic changes {found[0]}" + (f" and {len(found) - 1} more" if len(found) > 1 else "")
			+ ": the tests run with the packages installed in the main checkout, never with the topic's. Remove them from the commit "
			"and keep them in .gitignore")


def copyDirectory(name, main, target, tracked):
	"""Copies main's directory name into target, unless target has it (the base commit's own) or main has none."""
	source, goal = os.path.join(main, name), os.path.join(target, name)
	if os.path.lexists(goal) or not os.path.isdir(source):
		return
	if os.path.realpath(source) != os.path.join(os.path.realpath(main), name):
		raise PackagesMissing(f"{source} goes through a link: the packages must be installed in the repository itself")
	if os.path.realpath(os.path.dirname(goal)) != os.path.normpath(os.path.join(os.path.realpath(target), os.path.dirname(name))):
		raise PackagesMissing(f"{name} goes through a link the repository holds")
	if tracked and git.run(target, "check-ignore", "--quiet", "--", f"{name}/").returncode != 0:
		raise PackagesMissing(f"{name} is not ignored by git: add it to .gitignore")
	shutil.copytree(source, goal, symlinks=True)


def topicChanges(cwd, base):
	"""The paths that differ between base and the checkout cwd, untracked and ignored ones too: an export holds only what the
	commit does, so an ignored file in it was added by force."""
	changed = git.git(cwd, "diff", "--name-only", "--no-renames", "-z", base, "--").split("\0")
	return [path for path in [*changed, *git.git(cwd, "ls-files", "--others", "-z").split("\0")] if path]


def place(cwd, target, language, changed, tracked=True):
	"""Copies the language's package directories of cwd's repository into target. changed: the paths of target that the topic
	changes. tracked: target is a checkout git answers for (an export), so a directory git does not ignore there is refused: it
	would count as the topic's change."""
	names, files = packageDirs(language), namesOf(language, "package_files")
	if not names and not files:
		return
	refuseTopics(names, changed)
	main = os.path.dirname(git.gitDirs(cwd)[1])
	for name in names:
		copyDirectory(name, main, target, tracked)
	missing = [name for name in files if not os.path.isfile(os.path.join(target, name))]
	if missing:
		raise PackagesMissing(config.driverValue("driver_packages_missing_text").format(language=language.name,
			files=", ".join(missing), checkout=main))
