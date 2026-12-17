#!/usr/bin/env bash
# Print the target branch of a checkout (default: the working directory). Topics read their creation-time
# target record; the main checkout uses its current branch. The rule and flow mode are in homeconfig.py;
# this script only runs it.
# Usage: bash base-ref.sh [<checkout>]   Exit: 0 printed, 1 none found or an error (on stderr).
set -euo pipefail
here=$(dirname "$(readlink -f "$0")");
exec python3 "${here}/../config/homeconfig.py" integration-branch "${1:-.}";
