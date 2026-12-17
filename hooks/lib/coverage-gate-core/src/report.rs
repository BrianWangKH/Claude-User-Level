//! The one report the coverage gate prints, and the exit code of each status: 0 pass, 1 block, 2 error, 3 skipped.
//! `findings` is always empty for coverage: the report is the coverage map that --out receives on a pass.

use crate::coverage::Coverage;
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    Pass,
    Block,
    Error,
    Skipped,
}

impl Status {
    pub fn as_str(self) -> &'static str {
        match self {
            Status::Pass => "pass",
            Status::Block => "block",
            Status::Error => "error",
            Status::Skipped => "skipped",
        }
    }

    pub fn exit_code(self) -> u8 {
        match self {
            Status::Pass => 0,
            Status::Block => 1,
            Status::Error => 2,
            Status::Skipped => 3,
        }
    }
}

/// The timing of a run that started the command: `seconds` is the wall-clock time of that command (spawn to exit, or to the
/// kill on timeout) and `workers` the worker count it ran with ({workers}). Both are None when the command never ran (a
/// skip, or an error before the run). `measured` is true when a coverage report was produced and read (a pass with a
/// coverage map); a test-only run (no coverage command) is never measured. `missing` (the requested paths the coverage map
/// leaves out) and `derives_targets` (the command's targets come from the changed files) are set on a pass with a map and
/// on a test-only run (empty and false there), so they are None for a skip or an error.
#[derive(Clone, Debug, PartialEq)]
pub struct Report {
    pub status: Status,
    pub reason: String,
    pub problems: Vec<String>,
    pub seconds: Option<f64>,
    pub workers: Option<u32>,
    pub measured: bool,
    pub missing: Option<Vec<String>>,
    pub derives_targets: Option<bool>,
}

impl Report {
    pub fn pass(reason: String) -> Report {
        Report::new(Status::Pass, reason, vec![])
    }

    pub fn block(reason: String) -> Report {
        Report::new(Status::Block, reason, vec![])
    }

    pub fn skipped(reason: String) -> Report {
        Report::new(Status::Skipped, reason, vec![])
    }

    /// An error: never a pass. The problem is both the reason and the one problem listed.
    pub fn error(problem: String) -> Report {
        Report::new(Status::Error, problem.clone(), vec![problem])
    }

    fn new(status: Status, reason: String, problems: Vec<String>) -> Report {
        Report {
            status,
            reason,
            problems,
            seconds: None,
            workers: None,
            measured: false,
            missing: None,
            derives_targets: None,
        }
    }

    /// The same report with the timing of the coverage command that ran.
    pub fn timed(self, seconds: f64, workers: u32) -> Report {
        Report { seconds: Some(seconds), workers: Some(workers), ..self }
    }

    /// The same report with what a pass with a coverage map says: measured, the requested paths the map has no entry for
    /// (sorted), and whether the command's targets are derived from the changed files.
    pub fn covered(self, missing: Vec<String>, derives_targets: bool) -> Report {
        Report { measured: true, missing: Some(missing), derives_targets: Some(derives_targets), ..self }
    }

    /// The same report for a test-only run: no coverage was measured, so nothing is missing and nothing is derived.
    pub fn tests_only(self) -> Report {
        Report { missing: Some(vec![]), derives_targets: Some(false), ..self }
    }

    pub fn to_json(&self) -> Value {
        json!({
            "gate": "coverage",
            "status": self.status.as_str(),
            "reason": self.reason,
            "findings": [],
            "problems": self.problems,
            "seconds": self.seconds,
            "workers": self.workers,
            "measured": self.measured,
            "missing_in_report": self.missing,
            "derives_targets": self.derives_targets,
        })
    }
}

/// The normalized report --out receives: {repo-relative path: {line number: hits}}.
pub fn normalized_json(cover: &Coverage) -> Result<String, String> {
    serde_json::to_string(cover).map_err(|e| format!("the coverage report can't be written as JSON ({e})"))
}
