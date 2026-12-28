"""Share a passing pytest run with mutation in this driver process only.

Only an exported tree has a trusted identity. The checkout and tree cover source, tests and repo settings.
Keep the database outside the copies and let only the sandboxed coverage helper interpret its contents.
"""

import contextlib
import hashlib
import json
from pathlib import Path
import tempfile

from driver import config, git

_saved = {}


def compatible(profile):
	"""Only an identical pytest invocation with the normal coverage switches can replace the baseline."""
	select = profile.get("select")
	if not isinstance(select, dict) or select.get("kind") != "pytest-contexts":
		return False
	pytest = select.get("pytest")
	if not isinstance(pytest, list) or not pytest or profile.get("cwd", "") not in ("", ".") or profile.get("env"):
		return False
	return profile.get("coverage") == [*pytest, "--cov={changed_dirs}", "--cov-branch", "--cov-report=lcov:{report}"]


def identity(cwd, tree):
	quality = Path(cwd) / config.driverValue("driver_quality_config_file")
	if quality.is_symlink() or not quality.resolve().is_relative_to(Path(cwd).resolve()):
		return None
	profile = json.loads(quality.read_bytes())["languages"]["python"]
	if not isinstance(profile, dict) or not compatible(profile):
		return None
	digest = hashlib.sha256()
	for name in ("home.json", "local.json"):
		path = config.CONFIG_DIR / name
		if path.is_file():
			digest.update(path.read_bytes())
	return tree, digest.digest()


def measure(cwd, language, report, run):
	"""Keep scratch under run evidence so deleteRunData also collects leftovers after a killed driver."""
	checkout, tree = git.exportIdentity(cwd)
	if not tree or language != "python":
		return run([])
	old = _saved.pop(checkout, None)
	if old:
		old[1].cleanup()
	key = None
	with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
		key = identity(cwd, tree)
	if key is None:
		return run([])
	try:
		directory = tempfile.TemporaryDirectory(dir=Path(report).parent, prefix="mutation-contexts-",
			ignore_cleanup_errors=True)
		path = Path(directory.name)
		(path / "root").write_text(str(Path(cwd).resolve()), encoding="utf-8")
	except OSError:
		return run([])
	result = run(["--contexts-out", str(path / "data")])
	if result.status == "pass" and result.measured and (path / "data").is_file():
		_saved[checkout] = key, directory
	else:
		directory.cleanup()
	return result


def arguments(cwd, language):
	checkout, tree = git.exportIdentity(cwd)
	if language == "python" and tree and checkout in _saved:
		key, directory = _saved[checkout]
		with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
			if key == identity(cwd, tree):
				return ["--contexts-dir", directory.name]
	return []
