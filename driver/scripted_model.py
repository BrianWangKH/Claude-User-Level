"""A scripted stand-in for the model: a local Messages API that answers the real claude CLI with a fixed list of tool calls.

The LLM rehearsal uses it to try what a role must not do. No agent is asked to break a rule: the calls come from a list, and
the CLI under test (its tools, permissions and sandbox) is the real one. Every request is answered from the conversation it
carries: the next tool call while fewer results than calls are in it, then a closing text. It listens on loopback only, on a
free port, and keeps nothing it receives (a request carries the caller's credentials and prompt).
"""

import http.server
import json
import threading

LOOPBACK = "127.0.0.1"
USAGE = {"input_tokens": 1, "output_tokens": 1}


def resultsIn(messages):
	"""How many tool results the conversation holds."""
	return sum(1 for message in messages if isinstance(message.get("content"), list)
		for part in message["content"] if isinstance(part, dict) and part.get("type") == "tool_result")


def callId(number):
	return f"toolu_{number}"


def replyEvents(calls, request):
	"""The stream events that answer one request: the next (tool, input) of calls, or the closing text. A request without
	tools is one of the CLI's own side questions and gets the text."""
	number = resultsIn(request.get("messages", []))
	if request.get("tools") and number < len(calls):
		tool, arguments = calls[number]
		block = {"type": "tool_use", "id": callId(number), "name": tool, "input": {}}
		delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
		stop = "tool_use"
	else:
		block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "scripted end"}, "end_turn"
	message = {"id": f"msg_{number}", "type": "message", "role": "assistant", "model": request.get("model", ""), "content": [],
		"stop_reason": None, "stop_sequence": None, "usage": USAGE}
	return [{"type": "message_start", "message": message}, {"type": "content_block_start", "index": 0, "content_block": block},
		{"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
		{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": USAGE},
		{"type": "message_stop"}]


def handlerOf(calls):
	"""The request handler that answers with calls [(tool, input)]."""

	class Handler(http.server.BaseHTTPRequestHandler):
		def log_message(self, *args):  # nothing a request holds is written anywhere
			pass

		def do_GET(self):
			self.send_error(404)

		do_HEAD = do_GET

		def do_POST(self):
			try:
				request = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
			except ValueError:
				self.send_error(400)
				return
			self.send_response(200)
			self.send_header("content-type", "text/event-stream")
			self.end_headers()
			for event in replyEvents(calls, request):
				self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

	return Handler


class ScriptedModel:
	"""Context manager: serves calls [(tool, input)] while it is open; env() points a claude process at it."""

	def __init__(self, calls):
		self.server = http.server.ThreadingHTTPServer((LOOPBACK, 0), handlerOf(list(calls)))
		self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

	def __enter__(self):
		self.thread.start()
		return self

	def __exit__(self, *error):
		self.server.shutdown()
		self.server.server_close()
		self.thread.join()

	def env(self):
		"""The key is a placeholder: with one set the CLI does not send the person's own sign-in."""
		return {"ANTHROPIC_BASE_URL": f"http://{LOOPBACK}:{self.server.server_port}", "ANTHROPIC_API_KEY": "scripted-model",
			"NO_PROXY": LOOPBACK, "no_proxy": LOOPBACK, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
