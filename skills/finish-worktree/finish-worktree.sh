#!/usr/bin/env bash
# Check that a feature worktree can be removed (merged into its recorded target, clean: the one clean rule,
# scripts/clean_worktree.py) and, with --remove, remove it. The work is driver/finish_worktree_node.py (finishWorktree,
# the same code the driver's graph runs): it fetches origin first in origin flow mode, repeats every check before it
# removes anything, and records the merge and the finish in the local queue. This script only starts it. Run from the main
# checkout. The finish-worktree hook runs it with --remove outside the sandbox (the sandbox can't remove a worktree).
# Usage: bash finish-worktree.sh <topic | type/scope/topic> [--remove]
# Exit: 0 ready / removed, 1 not ready or removal failed (FAIL line), 2 usage, 3 error (fetch or helper).
set -u

here=$(dirname "$(readlink -f "$0")")
PYTHONPATH="${here}/../..${PYTHONPATH:+:${PYTHONPATH}}" exec python3 -m driver.finish_worktree_node "$@"
