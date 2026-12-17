#!/usr/bin/env bash
# Check whether a topic's branch conflicts with its target branch (base-ref.sh of the topic's worktree: the recorded target
# in its flow mode), without touching any working tree (git merge-tree). The work is driver/pr_conflict_node.py
# (checkConflict, the same code the driver's graph would run): in origin flow mode, run from the main checkout, it fetches
# origin first (a failed fetch is a refusal and nothing is checked). This script only starts it. The pr-conflict hook runs
# it outside the sandbox (the sandbox has no network) and denies the call. In a worktree, pass --local to check without a
# fetch (feature-flow wrap-up, which the sandbox runs).
# Usage: bash pr-conflict.sh <topic | type/scope/topic> [--local]
# Exit: 0 checked (MERGED / OK / CONFLICT on stdout), 1 refused (FAIL line), 2 usage, 3 error (flow mode or helper).
set -u

here=$(dirname "$(readlink -f "$0")")
PYTHONPATH="${here}/..${PYTHONPATH:+:${PYTHONPATH}}" exec python3 -m driver.pr_conflict_node "$@"
