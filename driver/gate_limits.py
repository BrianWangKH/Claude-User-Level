"""The resource limits of a gate that runs a repo's tests (coverage, mutation, the red check): the account's process count
and each process's private memory, the same two the hook suite runs in (hooks/lib/suite_command.py suiteLimits, home.json
hooks suite_process_headroom_count and suite_private_memory_max_kb). Set on the gate process, so every command it starts
inherits them: tests that recurse or grow without end fail their gate, not the machine.
Fails: closed. Limits that can't be worked out or set are an OSError or SubprocessError, a gate that did not start."""

from driver import adapter, project_test_command


def preexec(then=None):
	"""The preexec that sets the limits, then runs the preexec then (the gate's filesystem restriction), when given."""
	qg = project_test_command.hookLibrary()
	try:
		limit = qg.limitsPreexec(qg.suite_command.suiteLimits(qg.homeconfig.load("hooks")))
	except (KeyError, ValueError, TypeError, qg.homeconfig.ConfigError) as error:
		raise OSError(f"the test limits can't be worked out: {error}") from error

	def apply():
		limit()
		if then is not None:
			then()

	return apply


def runGateProcess(argv, cwd, restriction=None, env=None, **start):
	"""adapter.runGateProcess inside the limits; start: its passFds and onStarted."""
	return adapter.runGateProcess(argv, cwd, preexec=preexec(restriction), env=env, **start)
