"""The Python side of the config inventory, pure: the file's text comes in, the findings go to the Scope. Environment
names, the home's own paths, settings fallbacks and copies of setting values come from the file's statements. Path joins
and imports are resolved against the file's own location (static values only; anything else is not a finding)."""
import ast
import posixpath
import re
import sys

import inventory_refs
from inventory_text import jsonNames, placeholderPrefix, stringRefs

DYNAMIC = ("dyn",)  # a path part that is not static
HOME = ("home",)  # the home directory itself
PATH_PASS = {"os.path.abspath", "os.path.realpath", "os.path.normpath", "os.path.expanduser", "str", "os.fspath",
	"Path", "pathlib.Path", "PurePath", "pathlib.PurePath"}
PATH_CTORS = {"Path", "pathlib.Path", "PurePath", "pathlib.PurePath"}
# A .get() fallback counts when the key has an underscore or the receiver is named like a settings object:
# short keys (kind, name, usd) are read from many other dicts.
CONFIG_RECEIVER = re.compile(r"conf|default|setting|spec|limit|sel|lang|template|schema|rule", re.I)


class PyFile:
	"""The facts one Python file's scan shares: its path, its module-level string constants, whether it reaches the
	home's settings, and whether it is a test file."""

	def __init__(self, rel, names, readsSettings, inTests):
		self.rel = rel
		self.names = names
		self.readsSettings = readsSettings
		self.inTests = inTests


def pythonScan(scope, rel, text, inTests):
	try:
		tree = ast.parse(text)
	except SyntaxError:
		scope.add("parse_error", rel, "python")
		return
	pf = PyFile(rel, moduleStrings(tree), readsSettingsOf(scope, tree), inTests)
	docstrings, bounds = docstringIds(tree), sliceBounds(tree)
	for node in ast.walk(tree):
		if isinstance(node, ast.Constant) and id(node) not in docstrings:
			pythonConstant(scope, pf, node, bounds)
		elif isinstance(node, ast.Call):
			pythonCall(scope, pf, node)
		else:
			pythonEnvNode(scope, pf, node)
	if not scope.gitignored(rel.as_posix()):
		pythonReferences(scope, rel, tree)


def readsSettingsOf(scope, tree):
	"""Whether the file reaches the home's settings: it imports a home module or names a settings file."""
	if importedModules(tree) & scope.homeModules:
		return True
	return any(name in scope.configNames for node in ast.walk(tree)
		if isinstance(node, ast.Constant) and isinstance(node.value, str) for name in jsonNames(node.value))


def docstringIds(tree):
	found = set()
	for node in ast.walk(tree):
		if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
			body = node.body
			if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
				found.add(id(body[0].value))
	return found


def pythonConstant(scope, pf, node, bounds):
	if isinstance(node.value, str):
		stringRefs(scope, pf.rel, node.value)
	elif not pf.inTests and isinstance(node.value, (int, float)) and not isinstance(node.value, bool) \
			and id(node) not in bounds:
		scope.number(pf.rel, node.value, "literal", node.lineno)


def pythonEnvNode(scope, pf, node):
	"""Environment reads and sets that are subscripts, comparisons or ** dict unpacking of os.environ."""
	if isinstance(node, ast.Subscript) and isEnviron(node.value):
		subscriptEnv(scope, pf, node)
	elif isinstance(node, ast.Compare) and any(isEnviron(c) for c in node.comparators):
		compareEnv(scope, pf, node)
	elif isinstance(node, ast.Dict) and any(k is None and isEnviron(v) for k, v in zip(node.keys, node.values)):
		dictEnv(scope, pf, node)


def subscriptEnv(scope, pf, node):
	key = envName(pf.names, node.slice)
	if key:
		scope.env(pf.rel, "env_set" if isinstance(node.ctx, ast.Store) else "env_read", key, pf.inTests)


def compareEnv(scope, pf, node):
	key = envName(pf.names, node.left)
	if key:
		scope.env(pf.rel, "env_read", key, pf.inTests)


def dictEnv(scope, pf, node):
	for k in node.keys:
		key = constStr(k) if k is not None else None
		if key:
			scope.env(pf.rel, "env_set", key, pf.inTests)


def pythonCall(scope, pf, node):
	name = dotted(node.func)
	if name in ("Path.home", "pathlib.Path.home"):
		scope.add("home_path", pf.rel, "Path.home()")
	if isinstance(node.func, ast.Attribute) and node.args:
		argCall(scope, pf, node, name)


def argCall(scope, pf, node, name):
	"""A method or function call whose first argument is a name: an environment access, a loader lookup, or a settings
	fallback."""
	envKey = envName(pf.names, node.args[0])
	if envKey and name == "homeconfig.env":
		scope.add("env_lookup", pf.rel, envKey)
	key = argKey(node, name, envKey)
	if key:
		argAccess(scope, pf, node, name, key)


def argKey(node, name, envKey):
	"""The name a call gives: the environment name when the call reads or sets the environment, else the string argument."""
	func = node.func
	isEnvCall = isEnviron(func.value) or name == "os.getenv" or func.attr in ("setenv", "delenv")
	return envKey if envKey and isEnvCall else constStr(node.args[0])


def argAccess(scope, pf, node, name, key):
	func = node.func
	if func.attr in ("get", "setdefault", "pop") and isEnviron(func.value):
		scope.env(pf.rel, "env_set" if func.attr == "setdefault" else "env_read", key, pf.inTests)
	elif name == "os.getenv":
		scope.env(pf.rel, "env_read", key, pf.inTests)
	elif func.attr in ("setenv", "delenv"):
		scope.env(pf.rel, "env_set", key, pf.inTests)
	elif fallbackCall(scope, pf, node, key, name):
		scope.add("fallback", pf.rel, f"{key} -> {ast.unparse(node.args[1])}")


def fallbackCall(scope, pf, node, key, name):
	"""Whether a .get(key, default) call reads a settings key where settings are reachable (not the loader's own call)."""
	func = node.func
	return func.attr == "get" and len(node.args) == 2 and key in scope.keys and not pf.inTests and pf.readsSettings \
		and not (name or "").endswith("homeconfig.get") \
		and ("_" in key or CONFIG_RECEIVER.search(ast.unparse(func.value)))


def envName(names, node):
	"""An environment variable's name: a string literal or a module-level string constant."""
	if isinstance(node, ast.Name):
		return names.get(node.id)
	return constStr(node)


def moduleStrings(tree):
	"""Module-level NAME = "string" assignments (each name assigned once), for env names held in constants."""
	found, seen = {}, set()
	for stmt in tree.body:
		if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
			name = stmt.targets[0].id
			value = constStr(stmt.value)
			if name in seen:
				found.pop(name, None)
			elif value is not None:
				found[name] = value
			seen.add(name)
	return found


def importedModules(tree):
	"""Top-level names of every module the tree imports."""
	found = set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Import):
			found.update(alias.name.split(".")[0] for alias in node.names)
		elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
			found.add(node.module.split(".")[0])
	return found


def importedNames(node):
	"""The top-level module names one import statement brings in; none for other statements."""
	if isinstance(node, ast.Import):
		return [alias.name.split(".")[0] for alias in node.names]
	if isinstance(node, ast.ImportFrom) and node.module:
		return [node.module.split(".")[0]]
	return []


def sliceBounds(tree):
	"""ids of the number constants that bound a slice (`s[:300]`, `s[-3:]`): lengths of what is shown."""
	found = set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Slice):
			for part in (node.lower, node.upper, node.step):
				if isinstance(part, ast.UnaryOp) and isinstance(part.op, ast.USub):
					part = part.operand
				if isinstance(part, ast.Constant):
					found.add(id(part))
	return found


def isEnviron(node):
	return dotted(node) in ("os.environ", "environ")


def dotted(node):
	parts = []
	while isinstance(node, ast.Attribute):
		parts.append(node.attr)
		node = node.value
	if isinstance(node, ast.Name):
		parts.append(node.id)
		return ".".join(reversed(parts))
	if isinstance(node, ast.Call):
		inner = dotted(node.func)
		return f"{inner}()" if inner else None
	return None


def constStr(node):
	return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def singleAssignments(tree):
	"""name -> expression for names assigned exactly once in the file (any scope), so HERE = ... resolves."""
	found, seen = {}, set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
			name, value = node.targets[0].id, node.value
		elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
			name, value = node.target.id, node.value
		else:
			continue
		if name in seen:
			found.pop(name, None)
		else:
			found[name] = value
		seen.add(name)
	return found


def homeString(text):
	"""A string literal naming the home directory or a path under ~/.claude."""
	if text == "~":
		return HOME
	match = re.fullmatch(r"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/(.*))?", text)
	if not match:
		return None
	rest = match.group(1) or "."
	prefix = placeholderPrefix(rest)
	return ("loc", posixpath.normpath(prefix)) if prefix else None


def parentOf(value):
	if not value or value[0] != "loc":
		return None
	return ("loc", posixpath.normpath(posixpath.join(value[1], "..")))


def firstLocation(values):
	"""The first value that is a home location, else the first value that is set, else None."""
	return next((v for v in values if v and v[0] == "loc"), next((v for v in values if v), None))


def homeChild(text):
	"""(home base, rest) for the home's .claude directory or a path under it; (None, None) for any other name."""
	if text != ".claude" and not text.startswith(".claude/"):
		return None, None
	return ("loc", "."), text[len(".claude"):].lstrip("/") or "."


def joinSegment(base, text):
	"""(base joined with text, stop): stop is True when text holds a placeholder, which ends the path."""
	# A placeholder part (a glob "*.sh", a "{name}" template) ends the path: the segments before it are still checked,
	# the same cut the other forms make.
	prefix = placeholderPrefix(text)
	if prefix != text:
		return (("loc", posixpath.normpath(posixpath.join(base[1], prefix))) if prefix else base), True
	return ("loc", posixpath.normpath(posixpath.join(base[1], text))), False


def joinCall(name, node):
	"""Whether a call joins path parts: os.path.join, or a path constructor given more than one part."""
	return (name in PATH_CTORS and len(node.args) > 1) or (name == "os.path.join" and bool(node.args))


class PythonPaths:
	"""Static values of a Python file's path expressions: ("loc", path relative to the home root) for one
	built from the file's own location or the home directory with literal parts, DYNAMIC when such a base
	gets a part that isn't a literal, HOME for the home directory itself, None for anything else (a repo
	path, a function parameter: not a home reference)."""

	def __init__(self, rel, tree):
		self.rel = rel
		self.assigned = singleAssignments(tree)
		self.busy = set()

	def value(self, node):
		if isinstance(node, ast.Name):
			return self.name(node.id)
		if isinstance(node, ast.Call):
			return self.call(node)
		return self.expression(node)

	def expression(self, node):
		if isinstance(node, ast.Constant) and isinstance(node.value, str):
			return homeString(node.value)
		if isinstance(node, ast.Attribute) and node.attr == "parent":
			return parentOf(self.value(node.value))
		if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
			return self.join(self.value(node.left), [node.right])
		if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
			return firstLocation([self.value(v) for v in node.values])
		return None

	def name(self, name):
		if name == "__file__":
			return ("loc", self.rel)
		expr = self.assigned.get(name)
		if expr is None or name in self.busy:
			return None
		self.busy.add(name)
		try:
			return self.value(expr)
		finally:
			self.busy.discard(name)

	def call(self, node):
		name = dotted(node.func)
		if name in ("Path.home", "pathlib.Path.home"):
			return HOME
		if name in PATH_PASS and len(node.args) == 1:
			return self.value(node.args[0])
		if name == "os.path.dirname" and len(node.args) == 1:
			return parentOf(self.value(node.args[0]))
		if joinCall(name, node):
			return self.join(self.value(node.args[0]), node.args[1:])
		return self.method(node) if isinstance(node.func, ast.Attribute) else None

	def method(self, node):
		attr = node.func.attr
		if attr in ("resolve", "absolute", "expanduser") and not node.args:
			return self.value(node.func.value)
		if attr == "joinpath":
			return self.join(self.value(node.func.value), node.args)
		return None

	def string(self, node):
		if isinstance(node, ast.Name) and node.id in self.assigned and node.id not in self.busy:
			return constStr(self.assigned[node.id])
		return constStr(node)

	def join(self, base, parts):
		if base is None or base == DYNAMIC:
			return base
		for part in parts:
			text = self.string(part)
			if text is None:
				return DYNAMIC
			if base == HOME:
				base, text = homeChild(text)
				if base is None:
					return None
			if text.startswith("/"):
				return None
			base, stop = joinSegment(base, text)
			if stop:
				return base
		return base


def isJoin(node):
	if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
		return True
	if not isinstance(node, ast.Call):
		return False
	name = dotted(node.func)
	return name == "os.path.join" or (name in PATH_CTORS and len(node.args) > 1) \
		or (isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath")


def innerOf(node):
	"""The node a join is built on: the left side of `/`, the first argument of a call form, else the joined object."""
	if isinstance(node, ast.BinOp):
		return node.left
	if dotted(node.func) == "os.path.join" or dotted(node.func) in PATH_CTORS:
		return node.args[0]
	return node.func.value


def outermostJoins(tree):
	joins = [n for n in ast.walk(tree) if isJoin(n)]
	inner = {id(innerOf(node)) for node in joins}
	return [n for n in joins if id(n) not in inner]


def sysPathEntries(node):
	"""The sys.path entries one statement adds (insert, append, or a list assigned to sys.path), None for other statements."""
	if isinstance(node, ast.Call) and dotted(node.func) in ("sys.path.insert", "sys.path.append") and node.args:
		return node.args[-1:]
	if isinstance(node, ast.Assign) and isinstance(node.value, (ast.List, ast.Tuple)) and any(
			dotted(t.value if isinstance(t, ast.Subscript) else t) == "sys.path" for t in node.targets):
		return node.value.elts
	return None


def searchPathOf(paths, rel, tree):
	"""(directories, dynamic): the file's own directory plus every sys.path entry it adds; dynamic when an
	entry isn't a home location (then an unresolved import isn't a finding)."""
	dirs, dynamic = [posixpath.dirname(rel) or "."], False
	for node in ast.walk(tree):
		entries = sysPathEntries(node)
		for entry in entries or ():
			value = paths.value(entry)
			if value and value[0] == "loc":
				dirs.append(value[1])
			else:
				dynamic = True
	return list(dict.fromkeys(dirs)), dynamic


def pythonJoin(scope, rel, node, value):
	if value == DYNAMIC:
		scope.unchecked(rel, "dynamic join")
	elif value and value[0] == "loc":
		inventory_refs.checkRef(scope, rel, node.lineno, [value[1]], ast.unparse(node), "python join")


def importCheck(scope, rel, node, name, dirs, dynamic):
	"""One imported module name: standard and third-party names are skipped; the rest must resolve on the search path."""
	if name in sys.stdlib_module_names or name in scope.thirdParty or name == "__future__":
		return
	if any(scope.isFile(f"{d}/{name}.py") or scope.isDir(f"{d}/{name}") for d in dirs):
		scope.add("ref_checked", rel, "python import")
	elif dynamic:
		scope.unchecked(rel, "import with dynamic sys.path")
	else:
		scope.add("missing_ref", rel, f"line {node.lineno}: import {name} (not in {', '.join(dirs)})")


def pythonReferences(scope, rel, tree):
	"""Joins anchored at the file's own location or the home directory, and imports of home modules."""
	rel = rel.as_posix()
	paths = PythonPaths(rel, tree)
	for node in outermostJoins(tree):
		pythonJoin(scope, rel, node, paths.value(node))
	dirs, dynamic = searchPathOf(paths, rel, tree)
	if "homepath" in importedModules(tree) and any(scope.isFile(f"{d}/homepath.py") for d in dirs):
		dirs = list(dict.fromkeys(dirs + scope.homeSearch))
	for node in ast.walk(tree):
		if isinstance(node, ast.ImportFrom) and node.level:
			scope.unchecked(rel, "relative import")
		else:
			for name in importedNames(node):
				importCheck(scope, rel, node, name, dirs, dynamic)
