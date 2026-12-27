//! The `lint_gate` section of the Claude home's config: gate-runner-core's merged home config (config/home.json with the
//! mode's local file laid over it). Kept as a named entry point for the lint gate and its tests.

use gate_runner_core::config_merge;
use serde_json::Value;
use std::path::Path;

const SECTION: &str = "lint_gate";

/// The `lint_gate` section of the home at `home` (the directory that holds `config/`).
///
/// # Errors
///
/// The home's config cannot be merged (see `gate_runner_core::config_merge::section`).
pub fn section(home: &Path) -> Result<Value, String> {
    config_merge::section(home, SECTION)
}

/// The home's `quality` section (merged the same way): the function-length, parameter-count and nesting limits the native
/// rules and the own check take. Always read from the home, also with `--config`, so each number has one copy.
///
/// # Errors
///
/// The home's config cannot be merged (see `gate_runner_core::config_merge::section`).
pub fn quality(home: &Path) -> Result<Value, String> {
    config_merge::section(home, "quality")
}

/// The home's `gate_sandbox` section (merged the same way): the shared sandbox the linters run in.
///
/// # Errors
///
/// The home's config cannot be merged (see `gate_runner_core::config_merge::section`).
pub fn gate_sandbox(home: &Path) -> Result<Value, String> {
    config_merge::section(home, "gate_sandbox")
}

/// The home's `driver` section (merged the same way): the Landlock paths and the Python that sets them. Always read from
/// the home, also with `--config`.
///
/// # Errors
///
/// The home's config cannot be merged (see `gate_runner_core::config_merge::section`).
pub fn driver(home: &Path) -> Result<Value, String> {
    config_merge::section(home, "driver")
}
