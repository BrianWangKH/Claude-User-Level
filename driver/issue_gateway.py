"""Reads one GitHub Issue as untrusted input and prints a five-field analysis (plan TODO 1-4).

Run from the install root as `python3 -m driver.issue_gateway OWNER/REPO NUMBER`. Success prints one JSON object on
stdout: `source` (facts the host adds) and `summary` (the model's five fields). A refusal prints nothing on stdout and
one fixed code on stderr; the Issue text, the model's words and exception text are never printed.

The model's analysis runs in a sandboxed child (driver/issue_sandbox.py): it gets the title and body only, and the host
makes the one fixed inference call with its own key. When the sandbox is not available the Issue is refused; the
host never
makes the call itself in that case.
"""

import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from driver.config import ConfigError, runtimeValue
from driver.deadline import Deadline, runBounded
from driver.issue_sandbox import SandboxError, runAnalysis
from driver.runtime_profiles import resolveModel

GITHUB = "github"
INFERENCE = "inference"
GITHUB_HOST = "api.github.com"
GITHUB_PORT = 443
# The exact prefix of repository_url. Scheme, host and path are compared as written: a folded or
# look-alike host is refused.
GITHUB_REPO_URL = "https://api.github.com/repos/"
GITHUB_USER_AGENT = "claude-home-issue-gateway"
CHAT_PATH_SUFFIX = "/chat/completions"
READ_CHUNK_BYTES = 65536
MIN_SOCKET_TIMEOUT_SECONDS = 0.001  # a zero socket timeout would mean non-blocking; the deadline check ends the wait
NAME_PATTERN = re.compile(r"[A-Za-z0-9_.-]+")
NUMBER_PATTERN = re.compile(r"[1-9][0-9]*")
DIGITS_PATTERN = re.compile(r"[0-9]+")
TIMESTAMP_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
ISSUE_KEYS = ("number", "repository_url", "title", "body", "comments", "updated_at")
SUMMARY_TEXT_KEYS = ("reported_behavior", "expected_behavior")
SUMMARY_LIST_KEYS = ("reproduction_conditions", "proposed_changes", "open_questions")
SUMMARY_KEYS = frozenset(SUMMARY_TEXT_KEYS + SUMMARY_LIST_KEYS)
ALLOWED_CONTROL_CHARS = "\t\n\r"
COMMENT_OPEN = "<!--"
REPO_PARTS = 2  # OWNER and REPO
ARGUMENT_COUNT = 2  # OWNER/REPO and NUMBER
HTTP_OK = 200
HTTP_REDIRECT_FIRST = 300
HTTP_REDIRECT_AFTER = 400
HTTP_NOT_FOUND = 404
HTTP_DENIED = (403, 429)  # GitHub's rate limit and its forbidden reply get one code


class GatewayError(Exception):
	"""A refusal. `code` is a fixed word and the only text printed on failure."""

	def __init__(self, code):
		super().__init__(code)
		self.code = code


@dataclass(frozen=True)
class Settings:
	allowedRepos: tuple
	model: str
	systemPrompt: str
	responseMaxBytes: int
	fetchSeconds: int
	inferenceMaxBytes: int
	inferenceSeconds: int
	fieldMaxChars: int
	listMaxCount: int


@dataclass(frozen=True)
class Issue:
	title: str
	body: str
	comments: int
	updatedAt: str


def positiveInt(key):
	value = runtimeValue(key)
	if type(value) is not int or value <= 0:
		raise GatewayError("config")
	return value


def nonEmptyText(key):
	value = runtimeValue(key)
	if not isinstance(value, str) or not value:
		raise GatewayError("config")
	return value


def loadSettings():
	try:
		return Settings(
			allowedRepos=allowedRepos(runtimeValue("driver_issue_gateway_allowed_repos")),
			model=runtimeValue("driver_issue_gateway_model"),
			systemPrompt=nonEmptyText("driver_issue_gateway_system_prompt"),
			responseMaxBytes=positiveInt("driver_issue_gateway_response_max_bytes"),
			fetchSeconds=positiveInt("driver_issue_gateway_fetch_timeout_seconds"),
			inferenceMaxBytes=positiveInt("driver_issue_gateway_inference_max_bytes"),
			inferenceSeconds=positiveInt("driver_issue_gateway_inference_timeout_seconds"),
			fieldMaxChars=positiveInt("driver_issue_gateway_field_max_chars"),
			listMaxCount=positiveInt("driver_issue_gateway_list_max_count"),
		)
	except (ConfigError, KeyError) as error:
		raise GatewayError("config") from error


def allowedRepos(value):
	if not isinstance(value, list):
		raise GatewayError("config")
	repos = [splitRepo(text) if isinstance(text, str) else None for text in value]
	if any(repo is None for repo in repos):
		raise GatewayError("config")
	return tuple(repos)


def splitRepo(text):
	"""(owner, repo) when `text` is exactly two ASCII name segments; '.' and '..' are not names. Else None."""
	parts = text.split("/")
	if len(parts) != REPO_PARTS or not all(NAME_PATTERN.fullmatch(part) and part not in (".", "..") for part in parts):
		return None
	return tuple(parts)


def folded(repo):
	"""ASCII case-folded names. Only call on names that splitRepo accepted, so no look-alike letter folds in."""
	return tuple(part.lower() for part in repo)


def requestedSource(text, settings):
	"""The allowlist's spelling of the requested repository (plan R3). Refused unless listed."""
	repo = splitRepo(text)
	if repo is None:
		raise GatewayError("usage")
	for listed in settings.allowedRepos:
		if folded(listed) == folded(repo):
			return listed
	raise GatewayError("source-not-allowed")


def requestedNumber(text):
	if not NUMBER_PATTERN.fullmatch(text):
		raise GatewayError("usage")
	try:
		return int(text)
	except ValueError as error:  # more digits than Python converts (sys.get_int_max_str_digits)
		raise GatewayError("usage") from error


def analysisModel(settings):
	"""The catalog model and its provider, with the API key read from its environment variable (never printed).
	Refused when the model is unset, unknown or its key is missing."""
	if not settings.model:
		raise GatewayError("config")
	try:
		resolved = resolveModel(runtimeValue("driver_runtime_profiles"), settings.model)
	except (ConfigError, KeyError) as error:
		raise GatewayError("config") from error
	provider = resolved["provider"]
	key = None
	if provider["auth"]["type"] == "api_key":
		key = os.environ.get(provider["auth"]["env"])
		if not key:
			raise GatewayError("config")
	return resolved["model"], provider, key


def noDuplicateKeys(pairs):
	keys = [key for key, _ in pairs]
	if len(keys) != len(set(keys)):
		raise ValueError("duplicate key")
	return dict(pairs)


def refuseConstant(name):
	raise ValueError("constant " + name)


def decodeJson(data, stage):
	"""One JSON value from UTF-8 text: no duplicate keys, no NaN or Infinity. Any failure is a format error."""
	try:
		text = data.decode("utf-8") if isinstance(data, bytes) else data
		return json.loads(text, object_pairs_hook=noDuplicateKeys, parse_constant=refuseConstant)
	except (ValueError, RecursionError) as error:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
		raise GatewayError(f"{stage}-format") from error


def parseObject(data, stage):
	value = decodeJson(data, stage)
	if not isinstance(value, dict):
		raise GatewayError(f"{stage}-format")
	return value


def plainText(value):
	"""A string that encodes as UTF-8; a lone surrogate does not."""
	if type(value) is not str:
		return False
	try:
		value.encode("utf-8")
	except UnicodeEncodeError:
		return False
	return True


def isTimestamp(value):
	if type(value) is not str or not TIMESTAMP_PATTERN.fullmatch(value):
		return False
	try:
		datetime.strptime(value, TIME_FORMAT)
	except ValueError:
		return False
	return True


def repositoryMatches(url, repo):
	if type(url) is not str or not url.startswith(GITHUB_REPO_URL):
		return False
	found = splitRepo(url[len(GITHUB_REPO_URL):])
	return found is not None and folded(found) == folded(repo)


def isRequestedIssue(issue, repo, number):
	"""Whether the reply is the Issue that was asked for: no pull request, every key there, the same number and
	repository."""
	if "pull_request" in issue or any(key not in issue for key in ISSUE_KEYS):
		return False
	sameNumber = type(issue["number"]) is int and issue["number"] == number
	return sameNumber and repositoryMatches(issue["repository_url"], repo)


def isCount(value):
	return type(value) is int and value >= 0


def parseIssue(raw, repo, number):
	"""The Issue fields the gateway uses, validated (plan TODO 2). Other fields are ignored and never forwarded."""
	issue = parseObject(raw, GITHUB)
	if not isRequestedIssue(issue, repo, number):
		raise GatewayError(f"{GITHUB}-format")
	title, comments, updatedAt = issue["title"], issue["comments"], issue["updated_at"]
	body = "" if issue["body"] is None else issue["body"]
	if not (plainText(title) and plainText(body) and isCount(comments) and isTimestamp(updatedAt)):
		raise GatewayError(f"{GITHUB}-format")
	return Issue(title, body, comments, updatedAt)


def statusCode(stage, status):
	"""The fixed code of a reply that is not 200. GitHub's redirect, denial and not-found classes are told apart."""
	if stage == GITHUB:
		if HTTP_REDIRECT_FIRST <= status < HTTP_REDIRECT_AFTER:
			return "github-redirect"
		if status in HTTP_DENIED:
			return "github-denied"
		if status == HTTP_NOT_FOUND:
			return "github-not-found"
	return f"{stage}-status"


def isJsonType(value):
	return value is not None and value.split(";", 1)[0].strip().lower() == "application/json"


def readBody(response, stage, limit, deadline):
	"""The body of a 200 reply: at most `limit` bytes, at least the length it declares, before the deadline."""
	declared = response.getheader("Content-Length")
	if declared is not None:
		if not DIGITS_PATTERN.fullmatch(declared):
			raise GatewayError(f"{stage}-format")
		if int(declared) > limit:
			raise GatewayError(f"{stage}-too-large")
	chunks, total = [], 0
	while True:
		if deadline.expired():
			raise GatewayError(f"{stage}-timeout")
		chunk = response.read(READ_CHUNK_BYTES)
		if not chunk:
			break
		total += len(chunk)
		if total > limit:
			raise GatewayError(f"{stage}-too-large")
		chunks.append(chunk)
	body = b"".join(chunks)
	if declared is not None and len(body) < int(declared):
		raise GatewayError(f"{stage}-format")
	return body


@dataclass(frozen=True)
class Exchange:
	"""One request: its stage (which fixes the error codes), the request line and headers, the body, the reply limit
	in bytes and the deadline."""
	stage: str
	method: str
	path: str
	headers: dict
	body: bytes
	limit: int
	deadline: Deadline


def exchange(conn, call):
	"""One request and its 200 body. Every failure becomes a fixed code of `call.stage` (plan B05, B06). Redirects are
	never followed and failed requests are never retried."""
	stage = call.stage
	try:
		conn.request(call.method, call.path, body=call.body, headers=call.headers)
		response = conn.getresponse()
		if response.status != HTTP_OK:
			raise GatewayError(statusCode(stage, response.status))
		if stage == GITHUB and not isJsonType(response.getheader("Content-Type")):
			raise GatewayError(f"{stage}-format")
		return readBody(response, stage, call.limit, call.deadline)
	except TimeoutError as error:
		raise GatewayError(f"{stage}-timeout") from error
	except http.client.IncompleteRead as error:
		raise GatewayError(f"{stage}-format") from error
	except (OSError, http.client.HTTPException) as error:
		raise GatewayError(f"{stage}-transport") from error
	finally:
		conn.close()


def httpsConnection(host, port, timeout):
	"""The one way the gateway opens TLS, for GitHub and the model endpoint alike."""
	# nosemgrep: httpsconnection-detected — the default context verifies the certificate and host name.
	return http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())


def githubRequest(repo, number, settings, deadline):
	path = f"/repos/{repo[0]}/{repo[1]}/issues/{number}"
	headers = {"Accept": "application/vnd.github+json", "User-Agent": GITHUB_USER_AGENT}

	def work():
		timeout = max(deadline.remaining(), MIN_SOCKET_TIMEOUT_SECONDS)
		conn = httpsConnection(GITHUB_HOST, GITHUB_PORT, timeout)
		call = Exchange(GITHUB, "GET", path, headers, None, settings.responseMaxBytes, deadline)
		return exchange(conn, call)

	try:
		return runBounded(work, deadline)
	except TimeoutError as error:
		raise GatewayError(f"{GITHUB}-timeout") from error


def fetchIssue(repo, number, settings):
	deadline = Deadline(settings.fetchSeconds)
	return parseIssue(githubRequest(repo, number, settings, deadline), repo, number)


def chatPayload(settings, model, issue):
	"""The fixed system message and one user message holding only the title and body: the whole request body. The host
	builds it; nothing the sandboxed analysis sends changes it."""
	messages = [
		{"role": "system", "content": settings.systemPrompt},
		{"role": "user", "content": f"Title:\n{issue.title}\n\nBody:\n{issue.body}"},
	]
	return json.dumps({"model": model["id"], "messages": messages})


def providerConnection(provider, timeout):
	url = urlsplit(provider["base_url"])
	if url.scheme == "https":
		return httpsConnection(url.hostname, url.port or 443, timeout)
	return http.client.HTTPConnection(url.hostname, url.port or 80, timeout=timeout)


def chatPath(provider):
	return urlsplit(provider["base_url"]).path.rstrip("/") + CHAT_PATH_SUFFIX


def checkModelText(value, settings):
	if not plainText(value) or len(value) > settings.fieldMaxChars:
		raise GatewayError(f"{INFERENCE}-format")


def validateSummary(content, settings):
	"""The model's text as exactly the five fields (plan TODO 4). Content is data: nothing in it is acted on."""
	summary = parseObject(content, INFERENCE)
	if set(summary) != SUMMARY_KEYS:
		raise GatewayError(f"{INFERENCE}-format")
	for key in SUMMARY_TEXT_KEYS:
		checkModelText(summary[key], settings)
	for key in SUMMARY_LIST_KEYS:
		items = summary[key]
		if not isinstance(items, list) or len(items) > settings.listMaxCount:
			raise GatewayError(f"{INFERENCE}-format")
		for item in items:
			checkModelText(item, settings)
	return summary


def inferSummary(settings, model, provider, key, issue):
	"""The model's summary, from the sandboxed analysis (plan R14, R15, R18). The host makes the one fixed
	inference call
	with the key it keeps; the analyzer gets the title and body only and never the key or the endpoint."""
	deadline = Deadline(settings.inferenceSeconds)
	expected = chatPayload(settings, model, issue).encode("ascii")
	headers = {"Content-Type": "application/json"}
	if key is not None:
		headers["Authorization"] = f"Bearer {key}"
	path = chatPath(provider)
	job = {"title": issue.title, "body": issue.body}

	def performRequest():
		conn = providerConnection(provider, max(deadline.remaining(), MIN_SOCKET_TIMEOUT_SECONDS))
		call = Exchange(INFERENCE, "POST", path, headers, expected, settings.inferenceMaxBytes, deadline)
		return exchange(conn, call)

	try:
		content = runAnalysis(job, performRequest, settings.inferenceMaxBytes, deadline)
	except TimeoutError as error:
		raise GatewayError(f"{INFERENCE}-timeout") from error
	except SandboxError as error:
		raise GatewayError(error.code) from None
	return validateSummary(content, settings)


def contentSha256(issue):
	"""Hash of the title and body as one JSON array, so a change of the split between them changes the hash."""
	return hashlib.sha256(json.dumps([issue.title, issue.body]).encode("ascii")).hexdigest()


def isControl(char):
	return char not in ALLOWED_CONTROL_CHARS and unicodedata.category(char) in ("Cc", "Cf")


def warningsOf(issue):
	found = []
	if issue.comments > 0:
		found.append("comments_not_read")  # comments are never read (plan B11)
	if COMMENT_OPEN in issue.title or COMMENT_OPEN in issue.body:
		found.append("hidden_content")
	if any(isControl(char) for char in issue.title + issue.body):
		found.append("control_characters")
	return found


def sourceOf(repo, number, issue, now):
	"""The facts the host adds; the model cannot supply or change them (plan R10, R26)."""
	return {
		"repo": "/".join(repo),
		"number": number,
		"updated_at": issue.updatedAt,
		"fetched_at": datetime.fromtimestamp(now, UTC).strftime(TIME_FORMAT),
		"content_sha256": contentSha256(issue),
		"warnings": warningsOf(issue),
	}


def analyse(argv):
	if len(argv) != ARGUMENT_COUNT:
		raise GatewayError("usage")
	settings = loadSettings()
	repo = requestedSource(argv[0], settings)
	number = requestedNumber(argv[1])
	model, provider, key = analysisModel(settings)
	issue = fetchIssue(repo, number, settings)
	summary = inferSummary(settings, model, provider, key, issue)
	return {"source": sourceOf(repo, number, issue, time.time()), "summary": summary}


def refuse(code):
	sys.stderr.write(f"issue-gateway: {code}\n")
	return 1


def main(argv):
	try:
		result = analyse(argv)
	except GatewayError as error:
		return refuse(error.code)
	except KeyboardInterrupt:
		return refuse("interrupted")
	except Exception:  # a bug still refuses: one fixed code, never a traceback or any text of the Issue
		return refuse("internal")
	sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
	sys.stdout.flush()
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
