#!/usr/bin/env bash
# Entry point for `config/homeconfig.py flow-mode`. scripts/ is a working directory (settings.json
# additionalDirectories, writes denied), so a headless worker may run this path; a script path elsewhere under
# ~/.claude is refused there.
set -euo pipefail
exec python3 "$(dirname "$(readlink -f "$0")")/../config/homeconfig.py" flow-mode "$@"
