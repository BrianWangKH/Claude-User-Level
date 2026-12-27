#!/usr/bin/env bash
# Third-party engines, tools, libraries and binaries of the driver, the gates, the hooks and the mods: check them, or
# install the ones this script can. Every path and pin is read through config/homeconfig.py (home.json merged with
# local.json); none is copied here. Items are REQUIRED (something fails closed or cannot start without it) or OPTIONAL.
#   bash ~/.claude/install.sh                  check only: present / missing / wrong per item; exit 1 when a REQUIRED item
#                                        is missing or wrong
#   bash ~/.claude/install.sh --install        also install the missing REQUIRED items this script has a verified step for
#   bash ~/.claude/install.sh --install ID...  also install the named items (an OPTIONAL one only when named)
# Never runs sudo: system packages are printed for you to run. An item with no verified install step prints its
# instructions instead. Scanner, semgrep, guarddog and claude versions are not probed (their --version can reach the
# network); their presence is checked.
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The first step of every run, before any check or argument: the ignore file is `gitignore` in the repository (no dot,
# so git never reads it as this directory's ignore file) and `.gitignore` after a clone. A `gitignore` beside a
# different `.gitignore` is refused and neither file is changed; an identical one is removed (no content is lost).
# Only at the root of a clone or an installed home, or outside any repository: in a subdirectory of a repository
# the ignore file remains in place.
if SUB_OF_REPO="$(git -C "$SRC" rev-parse --show-prefix 2>/dev/null)" && [[ -n $SUB_OF_REPO ]]; then
  RENAME_HERE=0
else
  RENAME_HERE=1
fi
if (( RENAME_HERE )) && [[ -e $SRC/gitignore ]]; then
  if [[ ! -e $SRC/.gitignore ]]; then
    mv "$SRC/gitignore" "$SRC/.gitignore"
    echo "install.sh: renamed gitignore to .gitignore"
  elif cmp -s "$SRC/gitignore" "$SRC/.gitignore"; then
    rm "$SRC/gitignore"
    echo "install.sh: removed gitignore, identical to .gitignore"
  else
    echo "install.sh: refusing to overwrite .gitignore: it differs from gitignore; compare them, remove one, then run again" >&2
    exit 1
  fi
fi

CONF="$SRC/config/homeconfig.py"
INSTALL=0
NAMED=" "
REQ_BAD=0
UV=""
PIN=""
MANUAL=()

# Resolves a configured program or path: "~/" against HOME, "/..." as it is, a bare name on PATH, any other relative
# value from the installation root, and a "*" in one component by listing it (exactly one match, else nothing).
RESOLVE_PY='import glob, os, shutil, sys
value, root = sys.argv[1], sys.argv[2]
if not value:
    sys.exit(0)
if value.startswith("~/"):
    path = os.path.join(os.environ["HOME"], value[2:])
elif os.path.isabs(value):
    path = value
elif "/" not in value:
    print(shutil.which(value) or "")
    sys.exit(0)
else:
    path = os.path.join(root, value)
if "*" in path:
    found = glob.glob(path)
    if len(found) != 1:
        sys.exit(0)
    path = found[0]
print(os.path.normpath(path))'

cfg() { python3 "$CONF" get "$1" "$2"; }
jkey() { python3 -c 'import json, sys; v = json.loads(sys.argv[1])[sys.argv[2]]; print(v if isinstance(v, str) else json.dumps(v))' "$1" "$2"; }
resolve() { python3 -c "$RESOLVE_PY" "$1" "$SRC" 2>/dev/null || true; }
isExe() { [[ -n $1 && -f $1 && -x $1 ]]; }
probe() { timeout 10 "$@" 2>&1 | sed -n '1p' || true; }
depSpecs() { python3 -c 'import sys, tomllib; print("\n".join(tomllib.load(open(sys.argv[1], "rb"))["project"]["dependencies"]))' "$SRC/deps/pyproject.toml"; }

# The "NAME==VERSION" (or bare NAME) of a package deps/pyproject.toml lists.
pinSpec() {
  local line
  line="$(depSpecs | grep -E "^$1(==.+)?$" | sed -n '1p' || true)"
  printf '%s' "${line:-$1}"
}

# The version uv reports for NAME from the uv cache alone (--offline); empty when the cache has no such install.
uvVersion() { timeout 120 "$1" run --offline --no-project --with "$2" python -c 'import importlib.metadata as m, sys; print(m.version(sys.argv[1]))' "$3" 2>/dev/null || true; }

# The Cargo manifests of the gate and session binaries (toolchains.gate_binaries, session_binaries), resolved from the installation root.
gateManifests() {
  python3 -c 'import json, sys; [print(e["manifest"]) for k in sys.argv[1:] for e in json.loads(k)]' \
    "$(cfg toolchains gate_binaries)" "$(cfg toolchains session_binaries)" |
    while IFS= read -r m; do resolve "$m"; done
}

# Each check sets LEVEL, ITEM, ST (present | missing | wrong | not-configured | unverified), DETAIL, FIX and, when this
# script can install the item, AUTO (the install function). run_item prints the row and installs when asked.
run_item() {
  local fn=$1
  shift
  AUTO=""
  FIX=""
  "$fn" "$@"
  if [[ $INSTALL == 1 && ( $ST == missing || $ST == wrong ) && -n $AUTO ]]; then
    if [[ $LEVEL == REQUIRED || $NAMED == *" $ITEM "* ]]; then
      if ! "$AUTO"; then echo "install.sh: failed to install $ITEM" >&2; fi
      "$fn" "$@"
    fi
  fi
  printf '%-9s %-32s %-14s %s\n' "$LEVEL" "$ITEM" "$ST" "$DETAIL"
  if [[ $ST == missing || $ST == wrong ]]; then
    if [[ $LEVEL == REQUIRED ]]; then
      REQ_BAD=$((REQ_BAD + 1))
    fi
    MANUAL+=("$ITEM: ${FIX:-see the documentation of the tool}")
  fi
  return 0
}

check_config() {
  LEVEL=REQUIRED; ITEM=config
  FIX="fix the keys that 'python3 $CONF check' names in $SRC/config/local.json"
  local out
  if out="$(python3 "$CONF" check 2>&1)"; then
    ST=present; DETAIL="homeconfig.py check ok"
  else
    ST=wrong; DETAIL="$(printf '%s' "$out" | tail -n 1)"
  fi
}

check_git() {
  LEVEL=REQUIRED; ITEM=git
  FIX="install git with your system package manager (apt-get install git on Debian/Ubuntu; not run here)"
  local exe
  exe="$(command -v git || true)"
  if [[ -n $exe ]]; then ST=present; DETAIL="$exe, $(probe git --version)"; else ST=missing; DETAIL="not on PATH"; fi
}

check_python3() {
  LEVEL=REQUIRED; ITEM=python3
  FIX="install Python 3 with your system package manager (not run here); hooks run 'python3' ($SRC/settings.json)"
  local exe
  exe="$(command -v python3 || true)"
  if [[ -n $exe ]]; then ST=present; DETAIL="$exe, $(probe python3 --version)"; else ST=missing; DETAIL="not on PATH"; fi
}

check_uv() {
  LEVEL=REQUIRED; ITEM=uv
  FIX="install uv by its own documentation at the path toolchains.tools.uv names (not run here)"
  local exe
  exe="$(resolve "$(jkey "$(cfg toolchains tools)" uv)")"
  UV="$exe"
  if isExe "$exe"; then ST=present; DETAIL="$exe, $(probe "$exe" --version)"; else ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"; fi
}

# Resolve the locked requirements from local wheel files with a cold cache.
check_wheels() {
  LEVEL=REQUIRED; ITEM=offline-wheels; AUTO=install_wheels
  FIX="install Python venv support and run install.sh --install with network access"
  WHEELS="$(resolve "$(cfg driver driver_wheels)")"
  REQUIREMENTS="$SRC/deps/requirements.txt"
  if [[ -d $WHEELS && -n $UV && -f $REQUIREMENTS ]] &&
    "$UV" run --offline --no-cache --no-index --no-project --find-links "$WHEELS" --with-requirements "$REQUIREMENTS" python -c pass >/dev/null 2>&1; then
    ST=present; DETAIL="$WHEELS"
  else
    ST=missing; DETAIL="offline wheels unavailable at $WHEELS"
  fi
}

# Wheels only, and every download must match a hash of the lock.
install_wheels() (
  [[ -n $WHEELS && -f $REQUIREMENTS ]] || exit 1
  work="$(mktemp -d)" || exit 1
  trap 'rm -rf -- "$work"' EXIT
  python3 -m venv "$work/venv" &&
    "$work/venv/bin/python" -m pip download --only-binary=:all: --require-hashes --dest "$WHEELS" -r "$REQUIREMENTS"
)

# A package of deps/pyproject.toml, checked in the uv cache only (offline).
check_pin() {
  local name=$1 spec ver want
  PIN=$name
  spec="$(pinSpec "$name")"
  ITEM="pin:$name"
  LEVEL=OPTIONAL
  # The driver's offline launches need these.
  case $name in
    langgraph|langgraph-checkpoint-sqlite|pytest) LEVEL=REQUIRED ;;
  esac
  FIX="fill the uv cache once with network: uv run --no-project --with '$spec' python -c pass (the item's install step)"
  AUTO=install_pin
  if [[ -z $UV || ! -x $UV ]]; then
    ST=missing; DETAIL="uv is not available, so the cache cannot be read"; return 0
  fi
  ver="$(uvVersion "$UV" "$spec" "$name")"
  want=""
  if [[ $spec == *==* ]]; then want="${spec#*==}"; fi
  if [[ -z $ver ]]; then
    ST=missing; DETAIL="$spec is not in the uv cache (checked offline)"
  elif [[ -n $want && $ver != "$want" ]]; then
    ST=wrong; DETAIL="$ver in the cache, $want pinned"
  else
    ST=present; DETAIL="$spec (uv cache, offline)"
  fi
}

install_pin() { "$UV" run --no-project --with "$(pinSpec "$PIN")" python -c 'pass'; }

check_claude() {
  LEVEL=OPTIONAL; ITEM=claude
  FIX="install the Claude Code CLI by its own documentation so that driver_claude_command is on PATH (not run here)"
  local cmd exe
  cmd="$(cfg driver driver_claude_command)"
  exe="$(resolve "$cmd")"
  if isExe "$exe"; then ST=present; DETAIL="$exe (version not probed)"; else ST=missing; DETAIL="'$cmd' unavailable for Claude role execution"; fi
}

check_bwrap() {
  LEVEL=REQUIRED; ITEM=bwrap
  FIX="sudo apt-get install bubblewrap (0.8.0 or later; Debian/Ubuntu package name; other distros: their package manager; not run here)"
  local exe
  exe="$(resolve "$(cfg gate_sandbox bwrap_path)")"
  if ! isExe "$exe"; then
    ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"
  elif [[ -u $exe ]]; then
    ST=wrong; DETAIL="$exe is setuid, which excludes --disable-userns: no gate command would start"
  elif [[ "$(timeout 10 "$exe" --help 2>&1 || true)" != *--disable-userns* ]]; then
    ST=wrong; DETAIL="$exe has no --disable-userns (bubblewrap before 0.8.0): no gate command would start"
  else
    ST=present; DETAIL="$exe"
  fi
}

check_landlock() {
  local pin launcher
  ITEM=landlock-launcher
  launcher="$HOME/.local/libexec/claude-home/gate-sandbox" # the location the gate runtime uses
  pin="$(cfg gate_sandbox landlock_launcher_sha256)"
  if [[ -z $pin ]]; then
    LEVEL=OPTIONAL; ST=not-configured; DETAIL="pin empty: the bwrap-only gate profile runs"; FIX=""
    return 0
  fi
  LEVEL=REQUIRED
  FIX="build and install it by $SRC/ARCHITECTURE.md 'Optional Landlock gate profile' (manual; the pin must match its sha256)"
  if [[ ! -f $launcher ]]; then
    ST=missing; DETAIL="pinned, but no launcher at ${launcher:-<unresolved>}"; return 0
  fi
  local got
  got="$(sha256sum "$launcher" | cut -d' ' -f1)"
  if [[ $got == "$pin" ]]; then
    ST=present; DETAIL="$launcher matches the pin"
  else
    ST=wrong; DETAIL="sha256 $got, pinned $pin"
  fi
}

check_cargo() {
  LEVEL=REQUIRED; ITEM=cargo
  FIX="install the Rust toolchain (rustup or your package manager) so that toolchains.tools.cargo is on PATH (not run here)"
  local exe
  exe="$(resolve "$(jkey "$(cfg toolchains tools)" cargo)")"
  if isExe "$exe"; then ST=present; DETAIL="$exe, $(probe "$exe" --version)"; else ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"; fi
}

# The offline crate registry that every gate build reads (cargo build --offline --locked): each gate manifest must
# resolve with cargo metadata --offline --locked, which touches no network.
fetch_crates() {
  local cache cargoExe manifest manifests
  cache="$(resolve "$(cfg toolchains cargo_home)")"
  cargoExe="$(resolve "$(jkey "$(cfg toolchains tools)" cargo)")"
  [[ -n $cache ]] && isExe "$cargoExe" || return 1
  manifests="$(gateManifests)" || return 1
  while IFS= read -r manifest; do
    [[ -f $manifest ]] || return 1
    CARGO_HOME="$cache" "$cargoExe" fetch --locked --manifest-path "$manifest" || return 1
  done <<< "$manifests"
}

check_cargo_home() {
  LEVEL=REQUIRED; ITEM=cargo-registry; AUTO=fetch_crates
  FIX="with network, fetch the crates of every gate Cargo.lock into this CARGO_HOME: CARGO_HOME=<cargo_home> cargo fetch --locked --manifest-path <manifest> (manifests: $SRC/hooks/gates/*/Cargo.toml and $SRC/scripts/related-tests/Cargo.toml; not run here)"
  local home cargoExe m failed=""
  home="$(resolve "$(cfg toolchains cargo_home)")"
  cargoExe="$(resolve "$(jkey "$(cfg toolchains tools)" cargo)")"
  if [[ ! -d $home ]]; then
    ST=missing; DETAIL="no directory at ${home:-<unresolved>} (toolchains.cargo_home)"; return 0
  fi
  if ! isExe "$cargoExe"; then
    ST=missing; DETAIL="cargo is not available"; return 0
  fi
  while IFS= read -r m; do
    if ! CARGO_HOME="$home" "$cargoExe" metadata --offline --locked --format-version 1 --manifest-path "$m" >/dev/null 2>&1; then
      failed=$m; break
    fi
  done < <(gateManifests)
  if [[ -z $failed ]]; then
    ST=present; DETAIL="$home resolves every gate manifest offline"
  else
    ST=missing; DETAIL="offline metadata failed for $failed (its crates are not in $home)"
  fi
}

check_gate() {  # check_gate NAME DRIVER_KEY
  local name=$1 key=$2 exe
  LEVEL=REQUIRED; ITEM="gate:$name"; AUTO=install_gates
  FIX="python3 $SRC/hooks/tools/build-gates.py (offline cargo build; needs the cargo-registry item to pass)"
  exe="$(resolve "$(cfg driver "$key")")"
  if isExe "$exe"; then ST=present; DETAIL="$exe"; else ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"; fi
}

check_session() {  # check_session NAME: a session binary (toolchains.session_binaries), built with the gates
  local name=$1 exe
  LEVEL=REQUIRED; ITEM="session:$name"; AUTO=install_gates
  FIX="python3 $SRC/hooks/tools/build-gates.py (offline cargo build; needs the cargo-registry item to pass)"
  exe="$(resolve "$(cfg toolchains session_bin_dir)/$name")"
  if isExe "$exe"; then ST=present; DETAIL="$exe"; else ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"; fi
}

install_gates() { python3 "$SRC/hooks/tools/build-gates.py" "${ITEM#*:}"; }

# Install only at the standard per-user destinations. Custom paths are managed by their owner.
install_scanner() {
  local version goExe cargoExe bin
  version="$(jkey "$(cfg toolchains scanner_versions)" "$SCANNER_KEY")" || return 1
  [[ $version =~ ^[0-9]+[.][0-9]+[.][0-9]+$ ]] || return 1
  [[ ! -e $SCANNER_PATH && ! -L $SCANNER_PATH ]] || return 1
  bin="$(dirname "$SCANNER_PATH")"
  case $SCANNER_KEY in
    gitleaks|osv_scanner)
      goExe="$(resolve "$(jkey "$(cfg toolchains tools)" go)")"
      isExe "$goExe" || return 1
      if [[ $SCANNER_KEY == gitleaks ]]; then
        GOBIN="$bin" "$goExe" install "github.com/zricethezav/gitleaks/v8@v$version"
      else
        GOBIN="$bin" "$goExe" install "github.com/google/osv-scanner/v2/cmd/osv-scanner@v$version"
      fi ;;
    semgrep|guarddog)
      isExe "$UV" || return 1
      UV_TOOL_BIN_DIR="$bin" "$UV" tool install "$SCANNER_KEY==$version" ;;
    cargo_audit)
      cargoExe="$(resolve "$(jkey "$(cfg toolchains tools)" cargo)")"
      isExe "$cargoExe" || return 1
      "$cargoExe" install --locked --root "$HOME/.cargo" --version "=$version" cargo-audit ;;
    *) return 1 ;;
  esac
}

check_scanner() {  # check_scanner NAME security_gate.tools KEY
  local name=$1 key=$2 default
  LEVEL=REQUIRED; ITEM="scanner:$name"
  SCANNER_KEY=$key
  SCANNER_PATH="$(resolve "$(jkey "$(cfg security_gate tools)" "$key")")"
  FIX="install $name at the configured security_gate.tools.$key path"
  if isExe "$SCANNER_PATH"; then
    ST=present; DETAIL="$SCANNER_PATH (version not probed)"; return 0
  fi
  case $key in
    gitleaks|osv_scanner) default="$HOME/go/bin/$name" ;;
    semgrep|guarddog) default="$HOME/.local/bin/$name" ;;
    cargo_audit) default="$HOME/.cargo/bin/$name" ;;
    *) return 1 ;;
  esac
  if [[ $SCANNER_PATH == "$default" ]]; then AUTO=install_scanner; fi
  ST=missing; DETAIL="no executable at ${SCANNER_PATH:-<unresolved>}"
}

check_lint() {  # check_lint KEY ITEM_NAME: lint_gate.tools
  local key=$1 exe
  LEVEL=OPTIONAL; ITEM="lint:$2"
  FIX="install $key and set its absolute path at lint_gate.tools.$key in $SRC/config/local.json (not run here)"
  exe="$(jkey "$(cfg lint_gate tools)" "$key")"
  if [[ -z $exe ]]; then
    ST=not-configured; DETAIL="empty: that lint run is skipped with a warning"; FIX=""; return 0
  fi
  if [[ $exe != /* ]]; then
    ST=wrong; DETAIL="$exe is not an absolute path (lint_gate config error)"; return 0
  fi
  if isExe "$exe"; then ST=present; DETAIL="$exe"; else ST=missing; DETAIL="no executable at $exe"; fi
}

check_tool() {  # check_tool KEY: toolchains.tools, optional languages and tools
  local key=$1 exe
  LEVEL=OPTIONAL; ITEM=$1
  case $key in
    go|gofmt) FIX="install Go and set toolchains.tools.$key in $SRC/config/local.json (needed for Go repos and for go install of the scanners)" ;;
    systemd-run|systemctl) FIX="install the systemd user tools; without them cgroup_guard 'auto' runs without CPU and memory limits and says so once (hooks.cgroup_guard)" ;;
    cgroup-python) FIX="set toolchains.tools.cgroup-python in $SRC/config/local.json to an installed Python 3 outside any virtual environment, cache or temporary directory; without it cgroup_guard 'auto' runs without CPU and memory limits and says so once (hooks.cgroup_guard)" ;;
  esac
  exe="$(resolve "$(jkey "$(cfg toolchains tools)" "$key")")"
  if isExe "$exe"; then ST=present; DETAIL="$exe"; else ST=missing; DETAIL="no executable at ${exe:-<unresolved>}"; fi
}

check_mods() {
  LEVEL=OPTIONAL; ITEM=mods-runtime; ST=unverified; AUTO=""
  DETAIL="wt-pane is TypeScript (mods/wt-pane/hooks/*.ts[x]) that Claude Code itself runs; not run here"
  FIX="open the pane in Claude Code to verify the installed mod"
}

usage() { sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while (( $# )); do
  case $1 in
    --install)
      INSTALL=1
      shift
      while (( $# )) && [[ $1 != -* ]]; do
        NAMED+="$1 "
        shift
      done
      ;;
    -h|--help) usage; exit 0 ;;
    *) echo "install.sh: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

printf '%-9s %-32s %-14s %s\n' LEVEL ITEM STATUS DETAIL
ITEMS=(
  "check_config"
  "check_git"
  "check_python3"
  "check_uv"
  "check_wheels"
  "check_pin langgraph"
  "check_pin langgraph-checkpoint-sqlite"
  "check_claude"
  "check_bwrap"
  "check_landlock"
  "check_cargo"
  "check_cargo_home"
  "check_gate security-gate driver_security_gate_binary"
  "check_gate lint-gate driver_lint_gate_binary"
  "check_gate coverage-gate driver_coverage_gate_binary"
  "check_gate mutation-scan driver_mutation_scan_binary"
  "check_session related-tests"
  "check_scanner gitleaks gitleaks"
  "check_scanner semgrep semgrep"
  "check_scanner osv-scanner osv_scanner"
  "check_scanner cargo-audit cargo_audit"
  "check_scanner guarddog guarddog"
  "check_lint ruff ruff"
  "check_lint pyright pyright"
  "check_lint biome biome"
  "check_lint tsc tsc"
  "check_lint golangci-lint golangci-lint"
  "check_lint cargo clippy"
  "check_tool go"
  "check_tool gofmt"
  "check_tool systemd-run"
  "check_tool systemctl"
  "check_tool cgroup-python"
  "check_pin pytest"
  "check_pin pytest-cov"
  "check_pin pytest-xdist"
  "check_mods"
)
for entry in "${ITEMS[@]}"; do
  read -r -a words <<< "$entry"
  run_item "${words[@]}"
done

echo
echo "REQUIRED missing or wrong: $REQ_BAD"
if (( ${#MANUAL[@]} )); then
  echo "Not installed by this script (install by hand; the commands are not run here):"
  for line in "${MANUAL[@]}"; do
    echo "  - $line"
  done
fi
echo "Not verified here: scanner, semgrep, guarddog and claude versions; mods runtime."
(( REQ_BAD == 0 )) || exit 1
