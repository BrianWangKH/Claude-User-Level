#!/usr/bin/env bash
# Create a feature branch and its worktree at <parent of main repo>/worktrees/<topic>, from the configured target branch.
# The work is driver/create_worktree_node.py (createWorktree, the same code the driver's graph runs): it fetches origin
# first in origin flow mode, and makes every check before it creates anything. This script only starts it. Run from the
# main checkout. The new-worktree hook runs it outside the sandbox (the fetch needs the network).
# Usage: bash new-worktree.sh <type>/<scope>/<topic> [<target>]
# Exit: 0 created, 1 refused (FAIL line), 2 usage, 3 error (fetch or git step).
set -u

here=$(dirname "$(readlink -f "$0")")
PYTHONPATH="${here}/../..${PYTHONPATH:+:${PYTHONPATH}}" exec python3 -m driver.create_worktree_node "$@"
