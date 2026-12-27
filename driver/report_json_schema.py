"""The JSON Schema of each LLM role's report header, built from report-schema.json (the file the hooks read).

build(schema, role) is pure: the parsed report-schema.json in, the role's JSON Schema out. No field name, value or
pattern is copied into Python; all of it comes from the file. schemaFor(role) reads the file named by the config key
driver_report_schema_file. A role outside the file's roles has no schema (None), and the adapter passes none.

The schema is handed to the claude process by adapter.ClaudeCliAdapter through the flag named by driver_json_schema_flag.
The CLI accepts draft 7, but the API refuses a schema with allOf, anyOf or oneOf at its top level, so the process gets
toolSchema(): the same schema with its conditions as a description. The full schema stays the check: the adapter takes the header from the result's
structured_output and checks it with violation() (this module, the keywords build() emits): a missing or invalid one is
an error of the role, never a pass.
"""

import json
import pathlib
import re

from driver import config

SCHEMA_DRAFT = "http://json-schema.org/draft-07/schema#"
STATUS = "STATUS"
VERDICT = "VERDICT"
STATUS_DONE = "DONE"
VERDICT_CHANGES_REQUESTED = "CHANGES REQUESTED"
NONE_VALUE = "none"
API_REFUSED_TOP_LEVEL = ("allOf", "anyOf", "oneOf")  # the API answers 400 to a tool's input_schema that has one


def loadSchema(path):
	with open(path, encoding="utf-8") as handle:
		return json.load(handle)


def defaultSchemaPath():
	"""The configured report-schema.json, relative to the installation root."""
	return pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_report_schema_file")


def fieldSchema(spec):
	"""The JSON Schema of one header field: a string matching the field's pattern, or an array of such strings when the
	field may repeat (one line each)."""
	item = {"type": "string", "pattern": spec["pattern"], "examples": [spec["example"]]}
	if spec.get("repeat"):
		return {"type": "array", "items": item, "minItems": 1}
	return item


def build(schema, role):
	"""The JSON Schema of one role's report header, or None when the role is not in the schema's roles."""
	rule = schema["roles"].get(role)
	if rule is None:
		return None
	named = rule.get("required", []) + rule.get("when_done", []) + rule.get("when_changes", []) + rule.get("optional", [])
	properties = {name: fieldSchema(schema["fields"][name]) for name in dict.fromkeys(named)}
	out = {
		"$schema": SCHEMA_DRAFT,
		"title": f"{role} report header",
		"type": "object",
		"properties": properties,
		"required": list(rule.get("required", [])),
		"additionalProperties": False,
	}
	conditions = []
	if rule.get("when_done"):
		conditions.append({
			"if": {"properties": {STATUS: {"const": STATUS_DONE}}, "required": [STATUS]},
			"then": {"required": list(rule["when_done"])},
		})
	if rule.get("when_changes"):
		conditions.append({
			"if": {"properties": {VERDICT: {"const": VERDICT_CHANGES_REQUESTED}}, "required": [VERDICT]},
			"then": {"anyOf": [
				{"required": [name], "properties": {name: {"not": {"const": NONE_VALUE}}}}
				for name in rule["when_changes"]
			]},
		})
	if conditions:
		out["allOf"] = conditions
	return out


def toolSchema(schema):
	"""The schema the claude process is given: schema without the keywords the API refuses at the top level. The conditions
	they held are said in the description, so the model still knows them; violation() with the full schema enforces them."""
	out = {name: value for name, value in schema.items() if name not in API_REFUSED_TOP_LEVEL}
	sentences = [conditionText(condition) for condition in schema.get("allOf", [])]
	if sentences:
		out["description"] = " ".join(sentences)
	return out


def conditionText(condition):
	"""One if/then condition of build() as a sentence."""
	when = " and ".join(f"{name} is {sub['const']}" for name, sub in condition["if"]["properties"].items())
	then = condition["then"]
	if "anyOf" in then:
		names = ", ".join(name for branch in then["anyOf"] for name in branch["required"])
		return f"When {when}, at least one of these fields is required and not {NONE_VALUE}: {names}."
	return f"When {when}, these fields are required: {', '.join(then['required'])}."


def mutantSchemaFields():
	"""The mutant fields and their JSON Schema, read from the file named by driver_mutant_schema_file (relative to the home root)."""
	return loadSchema(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_mutant_schema_file"))


def greenMutantsSchema():
	"""The JSON Schema of the mutants for green cases (green_proof.py): objects with exactly the fields of the file named by
	driver_green_mutant_schema_file. No limit on their number: each green case needs one."""
	fields = loadSchema(pathlib.Path(config.CONFIG_DIR).parent / config.driverValue("driver_green_mutant_schema_file"))
	return {"type": "array",
		"items": {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}}


def mutantsSchema():
	"""The JSON Schema of the optional mutants field: a list of at most driver_mutants_max_count objects, each with exactly
	the fields and types of the mutant schema file (mutantSchemaFields). The mutation scan's plan is written from them."""
	fields = mutantSchemaFields()
	return {
		"type": "array",
		"maxItems": config.driverValue("driver_mutants_max_count"),
		"items": {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False},
	}


def schemaFor(role, schemaFile=None):
	"""The role's JSON Schema read from schemaFile (default: the configured report-schema.json), or None. A role in
	driver_mutants_roles also gets the two optional mutants fields (mutantsSchema, greenMutantsSchema) beside its header fields."""
	path = schemaFile if schemaFile is not None else defaultSchemaPath()
	out = build(loadSchema(path), role)
	if out is not None and role == "epic-pm":
		from driver.epic_plan import tasksSchema
		out["properties"]["tasks"] = tasksSchema()
		out["allOf"] = [{"if": {"properties": {STATUS: {"const": STATUS_DONE}}, "required": [STATUS]},
			"then": {"required": ["tasks"]}}]
	if out is not None and role in config.driverValue("driver_mutants_roles"):
		out["properties"][config.driverValue("driver_mutants_field")] = mutantsSchema()
		out["properties"][config.driverValue("driver_green_mutants_field")] = greenMutantsSchema()
	return out


def violation(schema, value):
	"""The reason value (a report header) breaks the role's schema, or "" when it fits. It covers exactly the keywords
	build(), mutantsSchema() and greenMutantsSchema() emit: an object with properties, required, additionalProperties false; fields of type
	string (pattern, minLength), integer (minimum, maximum), array (items, minItems, maxItems) and object (the same as the
	top level), and allOf if/then conditions. Not a general JSON Schema validator; any other value is a violation."""
	if not isinstance(value, dict):
		return "not an object"
	properties = schema.get("properties", {})
	unknown = sorted(set(value) - set(properties))
	if schema.get("additionalProperties") is False and unknown:
		return f"unknown field {unknown[0]}"
	for name in schema.get("required", []):
		if name not in value:
			return f"missing {name}"
	for name, got in value.items():
		if name in properties:
			reason = valueViolation(name, properties[name], got)
			if reason:
				return reason
	for condition in schema.get("allOf", []):
		if clauseHolds(condition["if"], value):
			reason = thenViolation(condition["then"], value)
			if reason:
				return reason
	return ""


def valueViolation(name, spec, got):
	"""The reason got breaks spec (one field's JSON Schema, or an item's), or "" when it fits."""
	kind = spec["type"]
	if kind == "array":
		if not isinstance(got, list):
			return f"{name} is not a list"
		if len(got) < spec.get("minItems", 0):
			return f"{name} has fewer than {spec['minItems']} items"
		if len(got) > spec.get("maxItems", len(got)):
			return f"{name} has more than {spec['maxItems']} items"
		for index, item in enumerate(got):
			reason = valueViolation(f"{name}[{index}]", spec["items"], item)
			if reason:
				return reason
		return ""
	if kind == "object":
		if not isinstance(got, dict):
			return f"{name} is not an object"
		properties = spec.get("properties", {})
		unknown = sorted(set(got) - set(properties))
		if spec.get("additionalProperties") is False and unknown:
			return f"{name} has unknown field {unknown[0]}"
		for required in spec.get("required", []):
			if required not in got:
				return f"{name} is missing {required}"
		for key, sub in properties.items():
			if key in got:
				reason = valueViolation(f"{name}.{key}", sub, got[key])
				if reason:
					return reason
		return ""
	if kind == "integer":
		if isinstance(got, bool) or not isinstance(got, int):
			return f"{name} {got!r} is not an integer"
		if got < spec.get("minimum", got) or got > spec.get("maximum", got):
			return f"{name} {got!r} is outside {spec.get('minimum')} to {spec.get('maximum')}"
		return ""
	if kind == "string":
		if not isinstance(got, str):
			return f"{name} {got!r} is not text"
		if len(got) < spec.get("minLength", 0):
			return f"{name} is shorter than {spec['minLength']} characters"
		if "pattern" in spec and not re.search(spec["pattern"], got):
			return f"{name} {got!r} does not match {spec['pattern']}"
		return ""
	return f"{name} has unsupported type {kind}"


def clauseHolds(clause, value):
	"""An if clause: its required fields are there and its const properties equal the value's."""
	if any(name not in value for name in clause.get("required", [])):
		return False
	return all(value[name] == sub["const"] for name, sub in clause.get("properties", {}).items() if name in value)


def thenViolation(then, value):
	missing = [name for name in then.get("required", []) if name not in value]
	if missing:
		return f"missing {missing[0]}"
	if "anyOf" in then and not any(branchHolds(branch, value) for branch in then["anyOf"]):
		return "none of the fields the verdict names is set"
	return ""


def branchHolds(branch, value):
	"""An anyOf branch: its required fields are there and none of its not-const properties equals the value's."""
	if any(name not in value for name in branch.get("required", [])):
		return False
	return not any(name in value and value[name] == sub["not"]["const"] for name, sub in branch.get("properties", {}).items())
