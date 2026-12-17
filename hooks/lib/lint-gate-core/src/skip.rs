//! The skip: a lint run whose tool is not available, so nothing was checked. The gate skips it with a warning that says
//! what was not checked, and still runs wherever the tools are there. Only "not available" is a skip: a tool that ran
//! and failed (its own error exit, unparsable output) and a broken install (a path that exists but is not executable)
//! stay errors. A relative tool path is a config error and stays one too.
//!
//! The probes read only the filesystem and the gate's own environment (`Context::python_env_active`, set by the
//! caller): the probe rules and their directory names are in the `lint_gate` config section.

use crate::config::{NOT_INSTALLED, NO_NODE_MODULES, NO_PYTHON_ENV};
use crate::{Context, Outcome};
use gate_runner_core::report::Report;
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

/// A run that did not happen. `warning` says what was not checked; `exit_code` is `lint_gate.skipped_exit_codes`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Skip {
    pub gate: String,
    pub warning: String,
    pub exit_code: i32,
}

impl Skip {
    /// The JSON of a skipped run: status `skipped`, no findings, no problems, one warning.
    #[must_use]
    pub fn to_json(&self) -> Value {
        json!({
            "gate": self.gate,
            "status": "skipped",
            "findings": [],
            "problems": [],
            "warnings": [self.warning],
        })
    }
}

/// The skip of `gate` for `reason` (a key of `lint_gate.skip_messages`).
#[must_use]
pub fn skipped(ctx: &Context, gate: &str, reason: &str) -> Outcome {
    Outcome::Skipped(Skip {
        gate: gate.to_string(),
        warning: ctx.config.skip_warning(reason, gate),
        exit_code: ctx.config.skipped_exit_code(),
    })
}

/// `Ok` when the tool `tool` (a key of `lint_gate.tools`) is installed: its path names an existing file. An empty path
/// or a path that names no file is not installed, and the run is skipped (`Err` holds that skip). A relative path is
/// an error (`Err` holds the error report).
///
/// # Errors
///
/// `Err` holds the outcome that ends the run: a skip, or an error report for a config problem.
pub fn installed(ctx: &Context, gate: &str, tool: &str) -> Result<(), Outcome> {
    match ctx.config.tool_installed(tool) {
        Ok(true) => Ok(()),
        Ok(false) => Err(skipped(ctx, gate, NOT_INSTALLED)),
        Err(problem) => Err(Report::error(gate, problem).into()),
    }
}

/// `Ok` when every target has a `node_modules` directory at or above its own directory, searched up to the repo root
/// (the root itself is searched too). That is where tsc resolves modules from. A target with none is a skip for the
/// whole run: tsc is not run on a partial tree, so no type check is reported as passed for a target it did not see.
///
/// # Errors
///
/// `Err` holds the skip (no `node_modules` for some target), or an error report when a target has no absolute path.
pub fn node_modules(ctx: &Context, gate: &str, targets: &[PathBuf]) -> Result<(), Outcome> {
    let name = ctx.config.node_modules_dir_name();
    for target in targets {
        let absolute = std::path::absolute(target).map_err(|e| {
            Outcome::from(Report::error(gate, format!("target {} has no absolute path ({e})", target.display())))
        })?;
        if !has_ancestor_dir(&absolute, ctx.repo, name) {
            return Err(skipped(ctx, gate, NO_NODE_MODULES));
        }
    }
    Ok(())
}

/// Whether `dir_name` is a directory of `path`'s parent or of one of its ancestors, the walk stopping after `root`.
fn has_ancestor_dir(path: &Path, root: &Path, dir_name: &str) -> bool {
    for dir in path.ancestors().skip(1) {
        if dir.join(dir_name).is_dir() {
            return true;
        }
        if dir == root {
            break;
        }
    }
    false
}

/// `Ok` when a Python environment is there: the gate's own environment sets the Python environment variable, or a
/// `python_env_dir_names` directory is at the repo root. Else the run is skipped.
///
/// # Errors
///
/// `Err` holds the skip.
pub fn python_env(ctx: &Context, gate: &str) -> Result<(), Outcome> {
    if ctx.python_env_active {
        return Ok(());
    }
    if ctx.config.python_env_dir_names().iter().any(|name| ctx.repo.join(name).is_dir()) {
        return Ok(());
    }
    Err(skipped(ctx, gate, NO_PYTHON_ENV))
}

/// The repo root for the probes: the first of `cwd` and its ancestors that holds `marker` (a file or a directory), or
/// `cwd` itself when none does.
#[must_use]
pub fn repo_root(cwd: &Path, marker: &str) -> PathBuf {
    cwd.ancestors().find(|dir| dir.join(marker).exists()).unwrap_or(cwd).to_path_buf()
}
