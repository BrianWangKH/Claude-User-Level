//! Security gates: each runs one scanner, reads its result and returns one `Outcome`: the `Report` of a run that
//! happened, or a `Skip` when an engine, rules or database the scan needs is not installed (nothing was scanned).
//! A skip is neither a pass nor an error: its warnings name every item that was not scanned.
//! Every error path fails closed (`Status::Error`); a pass needs an exit code the config lists
//! as passing plus a parsed report with no findings.

pub mod clock;
pub mod config;
pub mod freshness;
pub mod gates;
pub mod lockfile;
pub mod sandbox;
pub mod skip;
pub mod toml_lite;

/// The shared runner, report and validation (crate gate-runner-core), re-exported at their old paths.
pub use gate_runner_core::{home, report, runner, validate};

use clock::Clock;
use config::Config;
use report::Report;
use runner::Runner;
use skip::Skip;
use std::path::Path;

/// What a gate run gave: its report (the scan ran: pass, block or error), or a skip because something it needs is not
/// installed (`skip::Skip`). The process exit code is the report's (0, 1, 2) or the skip's (`skipped_exit_codes`).
#[derive(Debug)]
pub enum Outcome {
    Ran(Report),
    Skipped(Skip),
}

impl From<Report> for Outcome {
    fn from(report: Report) -> Outcome {
        Outcome::Ran(report)
    }
}

impl Outcome {
    /// The report of a run that happened.
    ///
    /// # Panics
    ///
    /// The run was skipped: a caller that expects a run (a test) gets the skip's warnings in the message.
    #[must_use]
    #[track_caller]
    pub fn ran(self) -> Report {
        match self {
            Outcome::Ran(report) => report,
            Outcome::Skipped(skipped) => panic!("{} was skipped: {:?}", skipped.gate, skipped.warnings),
        }
    }

    /// The process exit code: the report's (0, 1, 2) or the skip's.
    #[must_use]
    pub fn exit_code(&self) -> i32 {
        match self {
            Outcome::Ran(report) => report.exit_code(),
            Outcome::Skipped(skipped) => skipped.exit_code,
        }
    }

    /// The JSON the gate prints: a run's report, or a skip's (status `skipped`, its warnings).
    #[must_use]
    pub fn to_json(&self) -> serde_json::Value {
        match self {
            Outcome::Ran(report) => report.to_json(),
            Outcome::Skipped(skipped) => skipped.to_json(),
        }
    }
}

/// What a gate needs from its caller: config, the tool runner, the clock and a scratch directory.
pub struct Context<'a> {
    pub config: &'a Config,
    pub runner: &'a dyn Runner,
    pub clock: &'a dyn Clock,
    pub scratch: &'a Path,
}
