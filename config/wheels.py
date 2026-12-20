"""Where the installed wheels are (home.json driver.driver_wheels) and the {wheels} placeholder of the uv commands that
resolve from them. A leading ~ is the account's home directory, not $HOME: a run whose HOME is replaced (the strict suite
environment, apply's precheck, a gate sandbox) still reads the installed wheels, so no launcher passes their place on."""

import os
import pathlib
import pwd

PLACEHOLDER = "{wheels}"
OPTION = "--find-links"


def directory(configured):
	"""The configured wheels directory as an absolute path."""
	if configured == "~" or configured.startswith("~/"):
		try:
			return pwd.getpwuid(os.getuid()).pw_dir + configured[1:]
		except KeyError:  # a uid with no account entry: $HOME is all there is
			return os.path.expanduser(configured)
	return os.path.expanduser(configured)


def mounted(gate, configured):
	"""The gate_sandbox settings with the wheels directory among the read-only home paths. Derived here, not listed in
	home_read: a machine's local.json replaces that list whole, and the commands that name {wheels} would lose it."""
	return {**gate, "home_read": [*(gate.get("home_read") or []), directory(configured)]}


def environment(configured):
	"""The variable that lets uv commands which don't name {wheels} (a person's or a role's own) find them; {} with no
	such directory, since uv refuses a missing one."""
	found = directory(configured)
	return {"UV_FIND_LINKS": pathlib.Path(found).as_uri()} if os.path.isdir(found) else {}


def fill(args, configured):
	"""args with {wheels} replaced by the directory. With no such directory the --find-links pair is left out, since uv
	refuses a missing one; an offline run then resolves from its cache alone and fails naming the package."""
	found = directory(configured)
	if os.path.isdir(found):
		return [arg.replace(PLACEHOLDER, found) for arg in args]
	out = []
	for arg in args:
		if arg == PLACEHOLDER and out and out[-1] == OPTION:
			out.pop()
		else:
			out.append(arg)
	return out
