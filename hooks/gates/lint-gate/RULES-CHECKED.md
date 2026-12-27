# Lint rules and pins checked

Checked with the tools on this machine (ruff 0.17.6, cargo clippy 0.1.100, go vet / go build from /usr/local/go),
except where marked **unverified** (no binary of that tool was run here; its name or option was not confirmed offline). The
flag lists live in `config/home.json` (`lint_gate`): `clippy_flags`, `pyright_flags`, `biome_flags`, `tsc_flags`,
`golangci_flags`. The cognitive-complexity limit is one value there too: `cognitive_complexity_max` (15), used by clippy,
biome and golangci-lint. The rule files in this directory: `ruff.toml`, `pyrightconfig.json`, `biome.json`, `golangci.yml`
and `clippy.toml.template`. Four of them are templates, each holding quoted placeholders where a limit goes: `ruff.toml`
`"__PARAMS_MAX__"` and `"__LINE_LENGTH_MAX__"`; `clippy.toml.template` `"__COGNITIVE_COMPLEXITY_MAX__"`, `"__FUNCTION_LINES_MAX__"`, `"__PARAMS_MAX__"`,
`"__NESTING_MAX__"`; `biome.json` and `golangci.yml` `"__COGNITIVE_COMPLEXITY_MAX__"`. Every run renders a copy with the
configured numbers into its scratch directory and passes that copy to the tool. `render_rule` (lint-gate-core) refuses a
template that does not hold each placeholder its rule takes exactly once quoted, and one that holds a placeholder its rule
does not take. The E, W, F, B, SIM and UP selection is the plan's list (quality-gates Decision 6).

Where the numbers come from (one copy each): `lint_gate.cognitive_complexity_max` (15) for the cognitive limit;
`quality.function_lines_max` (50), `quality.params_max` (6), `quality.nesting_max` (4) and `quality.line_length_max` (120)
from the home's `quality` section, read by the lint gate through the config loader (`load::quality`). The lint-gate own
check reads the first three. `nesting_max` is the value the retired static gate used; `line_length_max` is the line length
of the home's own ruff style (`hooks/ruff.toml`).

## The four rules, per language

The four rules the lint gate must enforce for every language: unused import, function length, parameter count, block
nesting depth. A native linter enforces a rule when its rule name is confirmed for the installed version; otherwise the
lint-gate own check (static-gate-core) runs the rule, ported from the retired static gate, and the language's profile in
`hooks/lib/qg_langs.json` lists it under `own_rules`. An absent `own_rules` means the own check runs none for that language.

| Language (tool) | Unused imports | Function length | Parameter count | Nesting depth |
|---|---|---|---|---|
| Python (ruff, own) | ruff F401, on (in select F). Verified: real_ruff_blocks_an_unused_import | own check `function_lines`, limit `quality.function_lines_max`. ruff has no line-count rule (PLR0915 counts statements) | ruff PLR0913, on, `lint.pylint.max-args` = `params_max`. Verified: probe, max-args 6 flags 7 (self counts) | own check `nesting`, limit `quality.nesting_max`. ruff PLR1702 is preview-only (see below) |
| TypeScript (own; biome, tsc unverified) | own check `unused_import` (port of the retired rule; tsc `noUnusedLocals` and biome `noUnusedImports` names **unverified**, not turned on) | own check `function_lines` (biome `noExcessiveLinesPerFunction` **unverified**, not turned on) | own check `params` (biome `useMaxParams` **unverified**, not turned on) | own check `nesting` (biome has no depth rule) |
| Go (own; golangci-lint unverified) | not in the own check. An unused import is a compile error: `go vet` on this machine rejects it (`"os" imported and not used`, exit 1). The gate's path through golangci's typecheck reporting is **unverified** here | own check `function_lines` (golangci `funlen` **unverified**, not turned on) | own check `params` (golangci `revive` argument-limit **unverified**, not turned on) | own check `nesting` (golangci `nestif` checks if/else chains, not depth, and is unverified) |
| Rust (clippy) | rustc `unused_imports` through `-D warnings`. Verified: real_clippy_unused_import_blocks | clippy `too_many_lines` (pedantic, `-D`), threshold `function_lines_max`. Verified: real_clippy_too_many_lines_blocks | clippy `too_many_arguments` (`-D`), threshold `params_max`. Verified: real_clippy_too_many_arguments_blocks | clippy `excessive_nesting` (`-D`), threshold `nesting_max` + 1 (see below). Verified: real_clippy_excessive_nesting_blocks, real_clippy_nesting_at_the_limit_passes |
| JavaScript (own; biome unverified) | own check `unused_import` (the `javascript` profile of `qg_langs.json`, the TypeScript port without its type keys); biome handles `.js .jsx .mjs .cjs` for lint only | own check `function_lines` (same profile; tests `own_blocks_javascript_function_length`) | own check `params` (tests `own_blocks_javascript_unused_import_parameters_and_nesting`) | own check `nesting` (same test) |

The built-in checks cover function length, nesting and unused imports where no verified native check is configured.
Clippy also enforces `excessive_nesting`.

JavaScript (`.js` `.jsx` `.mjs` `.cjs`) has its own `javascript` profile, so the own check runs its four rules there, and also CCN,
WMC, duplicates and markers, as for TypeScript (the CCN and shape measures come from the tree-sitter TSX grammar).

Biome, tsc and golangci-lint require verification of the corresponding native checks before switching enforcement from the built-in checks.

## Clippy's nesting threshold: one more than `nesting_max`

Probe (clippy 0.1.100, `excessive-nesting-threshold = 4`): a function with three nested `if`s passes; with four nested `if`s
it is flagged (`this block is too nested`). Clippy counts the function body as the first level. So the rendered threshold
is `quality.nesting_max` + 1, which allows `nesting_max` nested blocks, the same depth the own check allows for Python, Go
and TypeScript. The offset is applied in `placeholder_values` (lint-gate-core `lib.rs`) and documented there.

## Complexity policy (what is left to the static gate)

The retired static gate (tree-sitter, Python, Go, TypeScript and TSX) checked CCN (ccn_max 10), function lines
(function_lines_max 50), parameter count (params_max 6), nesting (nesting_max 4) and class WMC (wmc_max 50). The lint-gate own
check carries CCN, WMC and, per the table above, the other four where a native linter does not. Cognitive complexity is a
different measure from nesting depth (it counts branches and adds a step for each nesting level), so the cognitive limit
does not stand in for the nesting limit.

Differences from the retired static gate (stricter or differently counted, never looser for the same code):
- ruff and clippy count `self` in the parameter count, the static gate does not: a method takes one parameter fewer than a
  plain function before it is flagged (verified by probe: a method with `self` and 6 more parameters is flagged at max 6).
  The own check for Go counts names (`a, b int` is two parameters; verified by real test `own_blocks_go_parameters_and_nesting`).
  For TypeScript the syntax count may include a `this` parameter, which the retired rule excluded (**not probed**).
- clippy's `too_many_lines` counts the body lines (the line after the signature up to the closing brace, blank and comment
  lines left out; probe: a body of 7 lines is `7/5`); the own check counts from the signature line to the closing line.
- A function whose parameter count the grammar gives no value for is a `measure` finding (fail closed), never a pass.

## Output formats

- `ruff check --help`: `--output-format json` is a listed value; `--ignore-noqa` and `--no-cache` are listed options.
- `cargo check --help` (`cargo clippy` takes the same options): `--message-format json`, `--locked`, `--offline`,
  `--all-targets` are listed options.
- **unverified** pyright: `--outputjson` prints `generalDiagnostics` (file, severity, message, rule, range.start.line 0-based).
  `--project <file>` takes a config file; with files on the command line the include list is ignored.
- **unverified** biome: `biome lint --reporter=json` prints `diagnostics` (category, description, location with
  `path` as an object with `file` in Biome 2 or a string in Biome 1, span as byte offsets, sourceCode). `--config-path`
  takes a directory holding biome.json. `--error-on-warnings`, `--max-diagnostics` are listed options.
- **unverified** tsc: no JSON output. `--pretty false` gives `file(line,col): error TSnnnn: message` per diagnostic. Its
  exit code with `--noEmit` and errors is 1 or 2 (both listed as block; a block with no parsed finding is an error).
  Files on the command line make tsc ignore tsconfig.json.
- **unverified** golangci-lint (v2): `run --output.json.path=stdout` prints `Issues` (array, or null when none) with
  `FromLinter`, `Text`, `Pos` (`Filename`, `Line`). The rule file is `version: "2"`; a v1 binary rejects it (an error).
  `--issues-exit-code=1` fixes the issue exit code. Open gap: golangci honours `//nolint` comments in the checked code
  and the gate has no config switch for that.

## ruff (ruff.toml)

| Code | Result | Source |
|---|---|---|
| E, F, W, B, SIM, UP (select) | exist; linter prefixes (pycodestyle, Pyflakes, flake8-bugbear, flake8-simplify, pyupgrade) | `ruff linter` |
| C90 (ignore) | exists (mccabe), stable | `ruff linter` |
| C901 | exists, stable | `ruff rule C901` |
| PLR0912 | exists, stable | `ruff rule PLR0912` |
| PLR0913 | exists, stable; **on** with `lint.pylint.max-args` = params_max | `ruff rule PLR0913`; probe (ruff 0.17.6, scratch dir): max-args 6 flags a 7-parameter function and a method with self and 6 parameters (7 > 6), not a 6-parameter function |
| F401 | exists; in select F, so on | `ruff rule F401` |
| PLR0915 | exists, stable (counts statements, not lines) | `ruff rule PLR0915` |
| W191 (ignore) | exists (pycodestyle, tab-indentation); **off**: the home's Python is tab-indented (`hooks/RULES.md` H2, checked by `conformance.py`). E101 (mixed spaces and tabs) stays on | `ruff rule W191`; probe (ruff 0.17.6, scratch dir): a tab-indented body gives no finding with W191 ignored |
| E501 | exists, stable; **on** (in select E) with `lint.pycodestyle.max-line-length` = `quality.line_length_max` (120). A tab counts as 4 columns (ruff's default `indent-width`). The same lint setting is the limit SIM108 keeps its one-line suggestion under: probe (scratch dir), an if/else whose ternary is 108 columns is no SIM108 at the default 88 and is one at 120, the same with `line-length` or `lint.pycodestyle.max-line-length` | `ruff rule E501`; probe (ruff 0.17.6, scratch dir): a tab and 121 characters is `Line too long (125 > 120)`; real_ruff_takes_tabs_and_flags_only_lines_over_line_length_max (120 columns pass, 121 block) |
| PLR1702 | exists, **preview-only**: `ruff rule PLR1702` says `--preview` is required. Probe: `select = ["PLR1702"]` without preview prints `Selection PLR1702 has no effect because preview is not enabled` and flags nothing. Not used: `--preview` would also switch the preview behaviour of the other selected rules (E, W, B, SIM, UP) | `ruff rule PLR1702`, probe in scratch dir |

Pins in the gate's ruff run, measured by real tests in `tests/lint_gate_real_tests.rs`:
- `--ignore-noqa`: `import os  # noqa: F401` blocks (real_ruff_noqa_comment_does_not_silence_a_rule).
- `--config <ruff.toml>` is the only config: a `ruff.toml` and a `pyproject.toml` with ignores in the checked
  directory do not loosen it (real_ruff_target_config_cannot_loosen_the_rules).
- `--no-cache`: no `.ruff_cache` is written into the checked tree.

## ruff: only the findings a change brings

`lint-gate ruff` (`lint-gate-core` `ruff.rs` `run_changed`, the one implementation every caller of the subcommand gets: the
driver's static gate and the `lint_gate.py` hook both run it through `driver/static_gate.py` `scanNative`) judges the change,
not the history of the files it touches, as CCN judges a new or changed function:

- The base is the own check's diff base: the flow mode and the target record (`static-gate-core` `gate/baseline.rs`
  `change_base`, which calls the own check's `flow_mode` and `diff_base`).
- A finding on a line the change added or edited blocks (`git diff -U0 -M <base>`, the own check's changed lines), so an old
  long line that is edited and still too long blocks.
- Every finding in a file the base does not have (added, untracked, or no regular file there) blocks.
- A finding on a line the change left alone blocks unless the base version of the file (its rename source for a renamed
  file) has the same finding at the line it was: the same rule and message, a `line <n>` the message names mapped onto the
  base too (F811 names the line it redefines). The base versions are linted with the same rendered rule file, from copies
  under the same names in a scratch directory. So an import the change left unused, a name it made a redefinition or an
  import it moved below code (E402) blocks; one the base already had does not. Each base finding answers for one current
  finding.
- A pass that left findings out says how many in its `notes`.
- With findings, a diff base that can't be found (also in origin mode, where the own check has nothing to check), a base
  version that can't be read and a base run that fails are each an error, never a pass. A run with no finding passes
  whatever the base: nothing is left to compare.

Tests: `tests/lint_gate_ruff_changed_tests.rs` (the CLI with a stand-in ruff in fixture checkouts),
`static-gate-core` `gate/baseline_tests.rs` (line map, base versions, renames, no base),
`real_ruff_judges_the_change_and_not_the_history_of_the_file` (real ruff), and in the driver suite
`driver/tests/test_static_gate_ruff_base.py` (not included in the public export; the driver's call of the built binary).

## pyright (pyrightconfig.json)

Rule file: `{"typeCheckingMode": "standard"}`, the default mode, with no rule overrides. Given with `--project`, so the
checked tree's pyrightconfig.json or pyproject.toml is never read. Every diagnostic is a finding; pyright exits 0 on
warnings, so a warning with a pass exit is an error (fail closed). Standard mode has no complexity rule.
Real tests: `real_pyright_blocks_a_wrong_assignment_and_passes_a_clean_file`,
`real_pyright_repo_config_cannot_loosen_the_rules` (LINT_GATE_REAL_PYRIGHT, **not run here**).
Unresolved imports of the checked code's dependencies are reported by pyright (a block) unless the environment resolves them;
the gate does not set a venv.

## biome (biome.json)

Rule template (the whole file; `"__COGNITIVE_COMPLEXITY_MAX__"` is replaced by `cognitive_complexity_max`):

```json
{
  "linter": {
    "enabled": true,
    "rules": {
      "recommended": false,
      "correctness": { "recommended": true },
      "complexity": {
        "noExcessiveCognitiveComplexity": {
          "level": "error",
          "options": { "maxAllowedComplexity": "__COGNITIVE_COMPLEXITY_MAX__" }
        }
      }
    }
  }
}
```

Biome runs `biome lint` only (no formatter, no assist). The gate renders the template into a scratch directory and passes
that directory with `--config-path`, so the checked tree's biome.json or biome.jsonc cannot loosen it. The template must be
named biome.json (config check). `--error-on-warnings` makes a warning a block.
Real tests: `real_biome_blocks_a_correctness_rule_and_passes_a_clean_file`,
`real_biome_repo_config_cannot_loosen_the_rules` (LINT_GATE_REAL_BIOME, **not run here**).
**Unverified**: the `noExcessiveCognitiveComplexity` name and its `options.maxAllowedComplexity` key; whether the
`correctness` group key takes `recommended` in this Biome version. Also unverified, and not turned on: `noUnusedImports`,
`noExcessiveLinesPerFunction` (`maxLines`), `useMaxParams` (`maxParams`).

## tsc (tsc_flags in config/home.json)

`tsc --noEmit --strict --pretty false --skipLibCheck --target ES2022 --module ESNext --moduleResolution bundler <files>`.
Strict mode is on the command line, and `--noEmit` and `--strict` are required by config validation. Files on the command
line make tsc ignore the checked tree's tsconfig.json, so a tsconfig with `strict: false` cannot switch the checks off
(real_tsc_strict_blocks_an_implicit_any_even_with_a_loosening_tsconfig, LINT_GATE_REAL_TSC, **not run here**).
`--skipLibCheck` skips .d.ts files, which keeps third-party declaration noise out of the block. Not covered: `.tsx`
files need a `--jsx` option, which is not set, so they report TS17004 as a block. Unused locals (`noUnusedLocals`, TS6133)
are **unverified** and not turned on; the own check's `unused_import` covers TypeScript imports.

## golangci-lint (golangci.yml)

Rule template (the whole file; the placeholder is replaced by `cognitive_complexity_max`):

```yaml
version: "2"
linters:
  default: standard
  enable:
    - gocognit
  settings:
    gocognit:
      min-complexity: "__COGNITIVE_COMPLEXITY_MAX__"
```

`standard` is golangci's default set: errcheck, govet, ineffassign, staticcheck, unused. gocognit is the only addition.
The gate renders the template into a scratch file and passes it with `--config`, so the module's own .golangci config is
never read, and runs in the module's directory over every package (the Go pattern written as three dots).
Go's function length, parameter count and nesting come from the lint-gate own check (`own_rules` of the `go` profile);
funlen, revive argument-limit and nestif are **unverified** and not turned on.
Real tests: `real_golangci_blocks_an_unchecked_error_and_ignores_the_module_config` (LINT_GATE_REAL_GOLANGCI, **not run here**).

## clippy (clippy_flags in config/home.json)

| Lint | Result | Source |
|---|---|---|
| -D warnings | `#![allow(warnings)]` with an unused variable still passed under `-D warnings` alone (measured), so `-F warnings` is added: forbid turns an in-source allow into an error. Covers rustc `unused_imports` | measured: real_clippy_in_source_allow_warnings_does_not_pass_deny_warnings; real_clippy_unused_import_blocks |
| -D clippy::pedantic | the pedantic group fails the build | measured: real_clippy_pedantic_lints_block (must_use_candidate) |
| -D clippy::cognitive_complexity | enforced; threshold `cognitive_complexity_max` (15), rendered into the run's clippy config | measured: real_clippy_cognitive_complexity_blocks (26 ifs, over 15) |
| -D clippy::too_many_lines | pedantic (also named by `-D`); threshold `too-many-lines-threshold` = `quality.function_lines_max` (50) | measured: real_clippy_too_many_lines_blocks (default limit); probe: `too-many-lines-threshold = 5` flagged a 7-line body as `7/5` |
| -D clippy::too_many_arguments | enforced; threshold `too-many-arguments-threshold` = `quality.params_max` (6); self is counted | measured: real_clippy_too_many_arguments_blocks (9 parameters, 9/6); probe: a method with `&self` and 6 parameters is 7/6 |
| -D clippy::excessive_nesting | enforced; threshold `excessive-nesting-threshold` = `quality.nesting_max` + 1 (the function body is a level; see above). It was `-A` before, on the ground that cognitive complexity covers nesting; it does not | `cargo clippy --explain clippy::excessive_nesting` (the config key is named there); probe: threshold 4 passes three nested ifs, flags four; measured: real_clippy_excessive_nesting_blocks, real_clippy_nesting_at_the_limit_passes |
| -F clippy::unwrap_used | exists (restriction group); an in-source `#![allow(clippy::unwrap_used)]` makes the crate fail, it does not pass | `cargo clippy --explain clippy::unwrap_used`; measured: real_clippy_in_source_allow_does_not_silence_an_unwrap |
| -F clippy::expect_used | exists (restriction group), same behaviour as unwrap_used | `cargo clippy --explain clippy::expect_used` |

No clippy lint in the list is preview-only; clippy has no preview mode.

The clippy rule template is `clippy.toml.template` (its name is not `clippy.toml`: clippy would read a `clippy.toml` in the
lint-gate crate's own directory, which is this directory, and an unrendered template is not a valid clippy config).
The gate renders it as `clippy.toml` into its scratch directory, `CLIPPY_CONF_DIR` points there, and the lines it holds are
`cognitive-complexity-threshold`, `too-many-lines-threshold`, `too-many-arguments-threshold` and
`excessive-nesting-threshold`, each from its configured value. A plain `cargo clippy` in the lint-gate crate reads nothing
from this directory.

Measured with the gate's flags through cargo clippy, `--all-targets`, `--locked`, with `CLIPPY_CONF_DIR` holding the gate's
configured thresholds:
- lint-gate-core: 31 findings before the stage-2 change, 0 after. The crate has no committed Cargo.lock, so the gate's
  `--locked` run needs one.
- gate-runner-core: 1 cognitive_complexity finding at threshold 15 (`hooks/lib/gate-runner-core/src/sandbox.rs:94`, complexity
  22). Not fixed (another agent edits that crate).
- merge-gate-core: 0 cognitive_complexity findings at threshold 15; 70 errors of other lints, not counted or fixed.
- lint-gate, test code: unwrap()/unwrap_err() and expect() calls and some pedantic lints are not fixed (test code is out of
  the change's scope).

Pins in the gate's clippy run, measured by real tests:
- `--all-targets`: an unwrap in `#[cfg(test)]` code blocks (real_clippy_checks_test_code_too).
- `CLIPPY_CONF_DIR` is a scratch directory holding only the rendered gate template: the crate's own `clippy.toml`
  (here `allow-unwrap-types`, which the control run shows does loosen unwrap) is not read; the gate still blocks
  (real_clippy_ignores_the_crates_own_clippy_toml).
- `--locked --offline`: the crate's `Cargo.lock` is used as it is.
- `CARGO_TARGET_DIR` is a gate scratch directory, removed after each run; the checked repository's `target/` is never
  written.
- The caller's `RUSTFLAGS` and `CARGO_TARGET_DIR` do not reach the tool (caller_env_does_not_reach_the_tools_and_clippy_is_pinned_by_env).

## Open point: repo-level limits

The static-gate-core evaluation merges the checked repo's `.claude/quality-gates.json` `limits` over the home's `quality`
section (`gate/evaluate.rs`). So a repo's own base config can raise `function_lines_max`, `params_max`, `nesting_max` or
`ccn_max` for the own check. This is the existing mechanism for `ccn_max`; the three new keys inherit it. Not changed here.
The native linters read the home's `quality` section only, so a repo's `limits` do not reach their rendered rule files:
`line_length_max` is read like `params_max`, from the home alone.
