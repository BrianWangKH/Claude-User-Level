"""The one rule for a resource limit set on a child: never raise the hard limit, cap to it.

Used by the hooks (qg_common.limitsPreexec, imported through homepath). Standard library only, so any tool can load it
without importing the hooks."""
import resource


def setWithinHard(which, value):
	"""Set limit which (soft and hard) to value, or when that is above the hard limit the process has (lowered after
	the numbers were worked out; no process may raise it) to that hard limit."""
	try:
		resource.setrlimit(which, (value, value))
	except ValueError:
		hard = resource.getrlimit(which)[1]
		if hard == resource.RLIM_INFINITY or value <= hard:
			raise
		resource.setrlimit(which, (hard, hard))
