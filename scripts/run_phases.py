"""The phases of a worker run, as hooks/lib/runstate.py works them out and publishes them and as the planning
session's readers (skills/repo-plan/published_status.py, run-result.py, worker-status.py) check them: in scripts/
because hooks and sandboxed sessions both use them; standard library only.

PHASES: every phase a run's status can carry. ACTIVE: the phases of a run that is still going. WAIT_ENDS: the
phases at which waiting for a run stops (run-status.py --wait, run-result.py --wait).
"""

PHASES = ("none", "launching", "running", "finishing", "ended", "orphan", "unknown")
ACTIVE = ("launching", "running", "finishing")
WAIT_ENDS = ("ended", "orphan", "unknown", "none")
