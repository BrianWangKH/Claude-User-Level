#!/usr/bin/env bash
# Entry point for ~/.claude/skills/feature-flow/verify-untouched.sh. scripts/ is a working directory (settings.json additionalDirectories, writes
# denied), so a headless worker may run this path; a script path elsewhere under ~/.claude is refused there.
set -euo pipefail
export -n SHELLOPTS  # these options stay here: the script exec'd below keeps its own
exec bash "$(dirname "$(readlink -f "$0")")/../skills/feature-flow/verify-untouched.sh" "$@"
