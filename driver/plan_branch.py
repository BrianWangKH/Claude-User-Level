"""The branch a topic's plan names. The plan carries one machine-readable line, `Branch: <type>/<scope>/<topic>` (the label
driver_plan_branch_label in home.json). The driver's start takes its --branch from that line when --branch is not given, and
wt launch reads the same line. branchOf refuses (PlanBranchError) a plan with no such line, with more than one, with a value
that is not a branch of driver_create_worktree_branch_pattern, and with a value whose last part is not the topic.
"""
import os
import re

from driver import config


class PlanBranchError(Exception):
	"""A plan that does not name a usable branch for its topic. The message is the reason (with the file or the value)."""


def topicPlanDirOf(mainDir):
	"""The main checkout's topic plans directory: <main>/plans/topics (driver_topic_plan_dir, the one value for it)."""
	return os.path.join(mainDir, config.driverValue("driver_topic_plan_dir"))


def topicPlanRelOf(topic):
	"""The topic's plan path relative to the main checkout, for messages: plans/topics/<topic>.md."""
	return os.path.join(config.driverValue("driver_topic_plan_dir"), f"{topic}.md")


def planFileOf(mainDir, topic):
	"""The topic's plan in the main checkout: <main>/plans/topics/<topic>.md (driver_topic_plan_dir)."""
	return os.path.join(topicPlanDirOf(mainDir), f"{topic}.md")


def branchOf(text, topic):
	"""The branch the plan text names for the topic; PlanBranchError when the line is missing, repeated, malformed or names
	another topic."""
	label = config.driverValue("driver_plan_branch_label")
	lines = [line.rstrip("\r\n") for line in text.splitlines() if line.startswith(label)]
	if not lines:
		raise PlanBranchError(config.driverValue("driver_plan_branch_missing_reason"))
	if len(lines) > 1:
		raise PlanBranchError(f"{config.driverValue('driver_plan_branch_repeated_reason')}: {len(lines)} lines start with {label}")
	value = lines[0][len(label):].strip()
	pattern = config.driverValue("driver_create_worktree_branch_pattern")
	if re.fullmatch(pattern, value) is None:
		raise PlanBranchError(f"{config.driverValue('driver_plan_branch_malformed_reason')}: {value!r} (pattern {pattern})")
	if value.rsplit("/", 1)[-1] != topic:
		raise PlanBranchError(f"{config.driverValue('driver_plan_branch_topic_reason')}: the line names {value!r}, "
			f"the topic is {topic!r}")
	return value


def branchInFile(path, topic):
	"""branchOf over the plan file at path; PlanBranchError when the file is missing or unreadable."""
	try:
		with open(path, encoding="utf-8") as handle:
			text = handle.read()
	except OSError as error:
		raise PlanBranchError(f"{config.driverValue('driver_plan_missing_reason')}: {path}") from error
	return branchOf(text, topic)
