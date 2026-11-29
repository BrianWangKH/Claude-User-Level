#!/usr/bin/env python3
"""How many pytest-xdist workers the hook suite starts (-n): what the available memory allows, at least 1 and at
most the CPUs this process may use (a tool, not a hook; hooks/lib/suite_command.py passes
its output to -n).

Usage: suite-workers.py [--meminfo PATH]
  Prints what the machine-wide ledger would grant now (hooks/lib/suite_ledger.py peek: MemTotal and MemAvailable
  from /proc/meminfo, --meminfo another file; home.json hooks suite_memory_share_factor and suite_worker_memory_kb;
  the memory the suites running now have reserved): min(cpus, max(1, floor(min(MemTotal x share - reserved,
  MemAvailable x share) / suite_worker_memory_kb))). Nothing is held: the suite started with the count reserves it
  itself (the test configuration, not included in the public version). Memory bounds the count because a worker that runs out of it can take the run (and
  other sessions) down; the CPU count only caps it, since a worker beyond it adds memory and processes without speed.
Exit 0 the count printed, 1 meminfo or a setting can't be used, 2 usage.
Fails: closed — no readable MemAvailable or an invalid setting is exit 1 with the reason, never a guessed count.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "lib"))  # homepath
import homepath  # noqa: E402,F401  (config/ and the hooks/ role directories on sys.path)
import homeconfig  # noqa: E402

import suite_command  # noqa: E402
from memory_fit import MEMINFO, fitCount, memAvailableKb  # noqa: E402,F401  (kept importable from here)

workerCount = suite_command.workerCount  # the one formula, kept under its name here


def main(argv):
	parser = argparse.ArgumentParser(description="Print the worker count (-n) for the hook suite.")
	parser.add_argument("--meminfo", default=MEMINFO, help="the meminfo file to read (default: %(default)s)")
	args = parser.parse_args(argv)
	try:
		count = suite_command.suiteWorkers(args.meminfo)
	except (OSError, ValueError, KeyError, homeconfig.ConfigError) as error:
		print(f"suite-workers: {args.meminfo}: {error}", file=sys.stderr)
		return 1
	print(count)
	return 0


if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
