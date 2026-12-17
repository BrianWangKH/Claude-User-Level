#!/usr/bin/env bash
# Entry point for `config/homeconfig.py flow-mode`. `scripts/` is an approved working directory in settings.json;
# callers in the interactive session and the LangGraph driver use this shared reader.
set -euo pipefail
exec python3 "$(dirname "$(readlink -f "$0")")/../config/homeconfig.py" flow-mode "$@"
