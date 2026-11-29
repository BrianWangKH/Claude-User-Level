#!/usr/bin/env bash
# Entry point for ~/.claude/skills/refactor/removed-table.py. Every program a session runs itself has its entry point
# in scripts/.
set -euo pipefail
exec python3 "$(dirname "$(readlink -f "$0")")/../skills/refactor/removed-table.py" "$@"
