"""Scripted stand-ins for the driver's model calls and gate runners: the test fakes, shared by the test suite (tests/conftest.py
re-exports them) and the graph rehearsal (rehearsal.py). They replace only what starts a model process or runs a gate binary;
the graph, the checkpoint store and git are the real ones.

FakeAdapter stands in for RoleRunner (runRole); FakeGates stands in for a gate runner (one (passed, message) per gate call).
"""

import os

from driver.adapter import RoleResult


class FakeAdapter:
	"""Stands in for RoleRunner: pops scripted headers per role and records every call.

	With write=True (default) every call also edits the worktree, as a developer would: it creates
	changes/<role>-<n>.txt, so a DONE round has a change to commit. qa writes under testDir.
	"""

	def __init__(self, script, write=True, testDir="src/driver/tests"):
		self.script = {role: list(headers) for role, headers in script.items()}
		self.calls = []
		self.write = write
		self.testDir = testDir

	def runRole(self, role, promptMd, budgetUsd, cwd):
		self.calls.append({"role": role, "prompt": promptMd, "budget": budgetUsd, "cwd": cwd})
		if self.write and role != "flow-judge":  # the judge is read-only; qa writes under a protected test path
			directory = os.path.join(cwd, self.testDir if role == "qa" else "changes")
			os.makedirs(directory, exist_ok=True)
			with open(os.path.join(directory, f"{role}-{len(self.calls)}.txt"), "w", encoding="utf-8") as handle:
				handle.write(promptMd)
		queue = self.script[role]
		header = dict(queue.pop(0)) if len(queue) > 1 else dict(queue[0])
		return RoleResult(ok=True, header=header, message="")

	def callsFor(self, role):
		return [call for call in self.calls if call["role"] == role]


class FakeGates:
	"""Stands in for the gate runner: pops scripted (passed, message) per gate."""

	def __init__(self, script):
		self.script = {gate: list(results) for gate, results in script.items()}
		self.calls = []

	def __call__(self, gate, cwd):
		self.calls.append({"gate": gate, "cwd": cwd})
		queue = self.script[gate]
		return queue.pop(0) if len(queue) > 1 else queue[0]

	def callsFor(self, gate):
		return [call for call in self.calls if call["gate"] == gate]
