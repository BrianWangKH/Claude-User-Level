"""Resolve named runtime profiles without loading credentials into role settings."""

import copy
import re
from urllib.parse import urlsplit

from driver.config import ConfigError

EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh")


def fields(value, required, optional=()):
	if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
		raise ConfigError("missing or unknown runtime fields, expected " + ", ".join(required))


def identifier(value):
	if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", value):
		raise ConfigError("invalid runtime identifier")
	return value


def providerUrl(text):
	try:
		url = urlsplit(text)
		port = url.port
	except ValueError as error:
		raise ConfigError("invalid provider URL") from error
	refused = (not url.hostname, url.username is not None, url.query, url.fragment, port == 0, any(c.isspace() for c in text))
	if any(refused):
		raise ConfigError("invalid provider URL")
	return url


def checkAuth(auth):
	if auth == {"type": "none"}:
		return
	fields(auth, ("type", "env"))
	if auth["type"] != "api_key" or not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", identifier(auth["env"])):
		raise ConfigError("expected API key environment variable name")


def providerSpec(value):
	fields(value, ("protocol", "base_url", "auth"), ("name",))
	if value["protocol"] != "openai-compatible" or not isinstance(value["base_url"], str):
		raise ConfigError("expected an OpenAI-compatible provider URL")
	url = providerUrl(value["base_url"])
	checkAuth(value["auth"])
	loopback = url.scheme == "http" and url.hostname in ("127.0.0.1", "::1") and value["auth"]["type"] == "none"
	if url.scheme != "https" and not loopback:
		raise ConfigError("HTTPS required except for unauthenticated loopback")
	return value


def checkCapabilities(value):
	caps = value["capabilities"]
	fields(caps, ("tools", "reasoning"))
	if caps["tools"] is not True or type(caps["reasoning"]) is not bool:
		raise ConfigError("builder requires tool support and explicit reasoning capability")
	efforts = value.get("efforts", [])
	if not isinstance(efforts, list) or any(level not in EFFORT_LEVELS for level in efforts):
		raise ConfigError("invalid reasoning levels")
	if (efforts and not caps["reasoning"]) or ("default_effort" in value and value["default_effort"] not in efforts):
		raise ConfigError("inconsistent reasoning capabilities")


def modelSpec(value, providers):
	fields(value, ("provider", "id", "context_size", "max_output", "capabilities"),
		("display_name", "efforts", "default_effort"))
	if identifier(value["provider"]) not in providers:
		raise ConfigError("unknown model provider")
	identifier(value["id"])
	if not isinstance(value.get("display_name", ""), str):
		raise ConfigError("invalid display name")
	limits = value["context_size"], value["max_output"]
	if any(type(n) is not int for n in limits) or not 0 < limits[1] <= limits[0]:
		raise ConfigError("invalid context or output limit")
	checkCapabilities(value)
	return value


def checkLimits(profile):
	for key in ("max_requests", "max_rounds"):
		if key in profile and (type(profile[key]) is not int or profile[key] <= 0):
			raise ConfigError(key + " must be a positive integer when set")


def profileSpec(profile, models, providers):
	if profile == {"runtime": "claude"}:
		return profile
	fields(profile, ("runtime", "model"), ("effort", "max_requests", "max_rounds"))
	checkLimits(profile)
	model = models.get(identifier(profile["model"]))
	if profile["runtime"] != "opencode" or model is None:
		raise ConfigError("unknown runtime or model")
	effort = profile.get("effort", model.get("default_effort"))
	if "effort" in profile and effort not in model.get("efforts", []):
		raise ConfigError("unsupported reasoning level")
	return {"runtime": "opencode", "model": model, "provider": providers[model["provider"]], "effort": effort,
		"max_requests": profile.get("max_requests"), "max_rounds": profile.get("max_rounds")}


def checkSections(data):
	fields(data, ("providers", "models", "profiles", "roles"))
	for entries in data.values():
		if not isinstance(entries, dict):
			raise ConfigError("runtime sections must be objects")
		for name in entries:
			identifier(name)


def catalog(data):
	"""The validated providers and models of a runtime catalog (shared by role profiles and the Issue gateway)."""
	checkSections(data)
	providers = {name: providerSpec(p) for name, p in data["providers"].items()}
	models = {name: modelSpec(m, providers) for name, m in data["models"].items()}
	return providers, models


def resolveModel(data, name):
	"""The catalog model `name` with its provider, for a caller that is not a role profile. Refuses a catalog that
	does not validate, and a name the catalog does not hold."""
	providers, models = catalog(data)
	if identifier(name) not in models:
		raise ConfigError("unknown model")
	model = models[name]
	return {"model": model, "provider": providers[model["provider"]]}


def resolve(data, known):
	providers, models = catalog(data)
	profiles = {name: profileSpec(p, models, providers) for name, p in data["profiles"].items()}
	resolved = {}
	for role, name in data["roles"].items():
		if role not in known or identifier(name) not in profiles:
			raise ConfigError("unknown role or profile")
		resolved[role] = copy.deepcopy(profiles[name])
	return resolved
