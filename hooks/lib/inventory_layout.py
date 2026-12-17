"""The layout of a scanned tree's hooks/lib/homepath.py, read as data, pure: the file's text comes in, the directories
homepath would put on sys.path come out. The file is never run (a scan must not execute what it scans): its layout
constants must be module-level literals. A file that can't be read as data raises LayoutError, which names the file."""
import ast

LAYOUT_NAMES = ("ROLE_DIRS", "ROOT_DIR", "SHARED_DIR", "CONFIG_DIR")  # hooks/lib/homepath.py's module-level layout constants


class LayoutError(Exception):
	"""The scanned tree's hooks/lib/homepath.py can't be read as data; the message names the file."""


def homepathDirs(label, text):
	"""The directories hooks/lib/homepath.py puts on sys.path (relative to the root): the literal layout constants of the
	file text, read as data. label names the file in an error."""
	layout = layoutConstants(label, parseLayout(label, text))
	roles, root, shared, config = (layout[name] for name in LAYOUT_NAMES)
	if not (isinstance(roles, (tuple, list)) and all(isinstance(role, str) for role in roles)
			and isinstance(root, str) and isinstance(shared, str) and isinstance(config, str)):
		raise LayoutError(f"{label}: {', '.join(LAYOUT_NAMES)} are a tuple of names and three names")
	return [f"hooks/{role}" for role in roles] + [shared, config, root]


def parseLayout(label, text):
	"""The module body of the file text; LayoutError for text that doesn't parse."""
	try:
		return ast.parse(text).body
	except (SyntaxError, RecursionError, MemoryError, ValueError) as error:
		raise LayoutError(f"{label}: can't be read as python ({error!r})") from error


def literalOf(label, node):
	"""The literal value of the assignment node's right side; LayoutError when it is not one."""
	try:
		return ast.literal_eval(node.value)
	except (ValueError, TypeError, RecursionError, MemoryError) as error:
		raise LayoutError(f"{label}: {node.targets[0].id} is not a literal ({error!r})") from error


def layoutConstants(label, body):
	"""{name: value} of the module-level literal assignments of LAYOUT_NAMES; LayoutError for a name it doesn't
	assign or a value that isn't a literal."""
	found = {}
	for node in body:
		if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) \
				and node.targets[0].id in LAYOUT_NAMES:
			found[node.targets[0].id] = literalOf(label, node)
	missing = [name for name in LAYOUT_NAMES if name not in found]
	if missing:
		raise LayoutError(f"{label}: no module-level literal for {', '.join(missing)}")
	return found
