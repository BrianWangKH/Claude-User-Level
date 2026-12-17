"""The private temp directory passed with --add-dir to a headless `claude -p` process, including LangGraph driver roles
and its verifier agent. The hook-suite temporary-directory checks also validate this configured root.

The session's sandboxed Bash sees Claude Code's sandbox $TMPDIR (home.json hooks headless_tmp_root, {uid} the user
id), but with permissions.blockReadsOutsideWorkingDirectories a read outside the working directories needs an
approval nobody gives in -p; --add-dir makes one directory reachable, never the shared root.

- ownTmpDir(name): <root>/<name>, created, and checked to be this user's own real directory right under the real
  root. The root is writable by every sandboxed session of the same user, so a planted <root>/<name> symlink (to
  ~/.claude, say) or a directory of another user would become the session's working directory: refused, and the
  root itself must be such a real directory too (a symlinked root would send every name elsewhere). The root's own
  parents may be links (macOS /tmp -> /private/tmp). TmpDirError (with the reason) when the name isn't one plain
  directory name, the directory can't be made, or a check fails; the caller fails its launch.
"""
import os
import stat
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402


class TmpDirError(Exception):
	"""No usable own temp directory for the session (module doc)."""


def root():
	"""The configured shared root with the uid filled in (hooks.headless_tmp_root)."""
	return homeconfig.load("hooks")["headless_tmp_root"].format(uid=os.getuid())


def ownTmpDir(name):
	"""<root>/<name>, created and checked (module doc); TmpDirError otherwise."""
	if not name or name in (".", "..") or os.path.basename(name) != name:
		raise TmpDirError(f"{name!r} is not one directory name; no temp directory")
	base = root()
	path = os.path.join(base, name)
	for where, make in ((base, os.makedirs), (path, os.mkdir)):  # the root first: through a symlinked root nothing is made
		try:
			make(where)
		except FileExistsError:
			pass
		except (OSError, ValueError) as error:
			raise TmpDirError(f"temp directory {where}: {error}") from error
		ownRealDir(where)
	return path


def ownRealDir(path):
	"""TmpDirError unless path is a real directory (not a symlink to one) of this user. Its parents may be links
	(macOS /tmp -> /private/tmp): only the shared root and the name below it are writable by other sessions."""
	try:
		info = os.lstat(path)
	except OSError as error:
		raise TmpDirError(f"temp directory {path}: {error}") from error
	if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
		raise TmpDirError(f"temp directory {path} is not a real directory (a symlink or another file): refused")
	if info.st_uid != os.getuid():
		raise TmpDirError(f"temp directory {path} is owned by uid {info.st_uid}, not {os.getuid()}: refused")
