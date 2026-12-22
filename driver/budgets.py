"""The per-role --max-budget-usd of the driver: the only module that reads the budget config.

roleBudgets(overrides) returns {role: usd} for every role in driver_agent_roles. A role's value is the first of:
the injected overrides (whoever starts a run passes them: the planning conversation's budgets, see fromConversation), home.json
driver_role_budget_usd_by_role[role], and home.json driver_role_budget_usd (the default of every other role). The old
estimate-history calculation is deliberately not connected here: the values are injected or configured, never computed.
"""

import math

from driver import config

BY_ROLE_KEY = "driver_role_budget_usd_by_role"
DEFAULT_KEY = "driver_role_budget_usd"
CONVERSATION_DEFAULT = "default"  # the planning conversation's budgets object: its part for every role


def _usd(value, source):
	if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
		raise config.ConfigError(f"{source}: a budget must be a positive number of USD, got {value!r}")
	return float(value)


def _refuseUnknownRoles(mapping, source, roles):
	unknown = sorted(set(mapping) - set(roles))
	if unknown:
		raise config.ConfigError(f"{source} names a role that is not in driver_agent_roles: {', '.join(unknown)}")


def fromConversation(spec):
	"""The overrides ({role: usd}, for roleBudgets) of the planning conversation's budgets object {"default": usd, "<role>": usd}.
	Both parts are optional. The default is expanded to every role, and a role's own value replaces it, so roleBudgets gives the
	conversation's values the priority over the config. {} when the object names nothing."""
	if not isinstance(spec, dict):
		raise config.ConfigError("budgets must be a map of role to USD")
	roles = config.driverValue("driver_agent_roles")
	named = {role: value for role, value in spec.items() if role != CONVERSATION_DEFAULT}
	_refuseUnknownRoles(named, "budgets", roles)
	overrides = {}
	if CONVERSATION_DEFAULT in spec:
		default = _usd(spec[CONVERSATION_DEFAULT], f"budgets.{CONVERSATION_DEFAULT}")
		overrides = {role: default for role in roles}
	for role, value in named.items():
		overrides[role] = _usd(value, f"budgets[{role!r}]")
	return overrides


def roleBudgets(overrides=None):
	"""{role: usd} for every agent role. overrides: {role: usd} from the caller; it wins over the config."""
	roles = config.driverValue("driver_agent_roles")
	if isinstance(overrides, dict) and set(overrides) == set(roles):
		# A complete map is a run snapshot: validate it without making current budget config a resume dependency.
		return validateSnapshot(overrides)
	byRole = config.driverValue(BY_ROLE_KEY)
	if not isinstance(byRole, dict):
		raise config.ConfigError(f"{BY_ROLE_KEY} must be a map of role to USD")
	if overrides is None:
		overrides = {}
	if not isinstance(overrides, dict):
		raise config.ConfigError("budgets must be a map of role to USD")
	_refuseUnknownRoles(byRole, BY_ROLE_KEY, roles)
	_refuseUnknownRoles(overrides, "budgets", roles)
	default = _usd(config.driverValue(DEFAULT_KEY), DEFAULT_KEY)
	result = {}
	for role in roles:
		if role in overrides:
			result[role] = _usd(overrides[role], f"budgets[{role!r}]")
		elif role in byRole:
			result[role] = _usd(byRole[role], f"{BY_ROLE_KEY}[{role!r}]")
		else:
			result[role] = default
	return result


def validateSnapshot(snapshot, *, beforeHotFix=False, beforeEpic=False):
	"""Validate a fully resolved run snapshot without consulting budget defaults or per-role config."""
	roles = config.driverValue("driver_agent_roles")
	if beforeEpic:
		roles = [role for role in roles if role not in ("epic-pm", "epic-reviewer")]
	if beforeHotFix:
		roles = [role for role in roles if role != "hot-fix-worker"]
	if not isinstance(snapshot, dict) or set(snapshot) != set(roles):
		raise config.ConfigError("run budget snapshot must contain exactly every driver_agent_roles entry")
	return {role: _usd(snapshot[role], f"run budget snapshot[{role!r}]") for role in roles}
