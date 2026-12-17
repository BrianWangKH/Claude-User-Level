//! `mutation-scan` core: the text mutants of the changed lines a coverage run executed, their selection
//! and execution. Each slot runs tests in its own sandboxed scratch copy. `plan` runs no test; `run` runs the
//! language's test command through the shared sandbox, with the runner injected by the caller.

pub mod apply;
pub mod baseline;
pub mod command;
pub mod compare;
pub mod config;
pub mod contexts;
pub mod copy;
pub mod coverage;
pub mod facts;
pub mod file;
pub mod input;
pub mod invoke;
pub mod line;
pub mod mutant;
pub mod outcome;
pub mod pattern;
pub mod plan;
pub mod profile;
pub mod report;
pub mod reuse;
pub mod scan;
pub mod select;
pub mod slots;
pub mod text;
pub mod timeout;

use std::path::PathBuf;

/// The Claude home of the running gate (gate-runner-core's rule: the installed home, else the source tree).
pub fn home_root(manifest_dir: &str) -> Result<PathBuf, String> {
    gate_runner_core::home::home_root("mutation-scan", manifest_dir)
}
