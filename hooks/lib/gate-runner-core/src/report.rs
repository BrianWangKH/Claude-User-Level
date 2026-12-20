//! The one report every gate returns, and the rule that turns a tool's exit code into its status.

use crate::exit::ExitCodes;
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Status {
    Pass,
    Block,
    Error,
}

impl Status {
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Status::Pass => "pass",
            Status::Block => "block",
            Status::Error => "error",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Finding {
    pub tool: String,
    pub rule: String,
    pub path: String,
    pub line: Option<i64>,
    pub message: String,
}

#[derive(Clone, Debug)]
pub struct Report {
    pub gate: String,
    pub status: Status,
    pub findings: Vec<Finding>,
    pub problems: Vec<String>,
    /// What the run saw and did not count against the result; never part of the decision.
    pub notes: Vec<String>,
}

impl Report {
    #[must_use]
    pub fn error(gate: &str, problem: String) -> Report {
        Report {
            gate: gate.to_string(),
            status: Status::Error,
            findings: vec![],
            problems: vec![problem],
            notes: vec![],
        }
    }

    /// Exit code for the caller: 0 pass, 1 block, 2 error. Every non-zero blocks.
    #[must_use]
    pub fn exit_code(&self) -> i32 {
        match self.status {
            Status::Pass => 0,
            Status::Block => 1,
            Status::Error => 2,
        }
    }

    pub fn to_json(&self) -> Value {
        let mut value = json!({
            "gate": self.gate,
            "status": self.status.as_str(),
            "findings": self.findings.iter().map(finding_json).collect::<Vec<Value>>(),
            "problems": self.problems,
        });
        if !self.notes.is_empty() {
            value["notes"] = json!(self.notes);
        }
        value
    }
}

fn finding_json(finding: &Finding) -> Value {
    json!({
        "tool": finding.tool,
        "rule": finding.rule,
        "path": finding.path,
        "line": finding.line,
        "message": finding.message,
    })
}

/// The status from the tool's exit code. Problems, a pass exit with findings (the two disagree)
/// and an unlisted exit code all give `Error`, so a report field can never turn a block into a pass.
#[must_use]
pub fn decide(
    gate: &str,
    exit: i32,
    codes: &ExitCodes,
    findings: Vec<Finding>,
    mut problems: Vec<String>,
) -> Report {
    let status = if !problems.is_empty() {
        Status::Error
    } else if codes.pass.contains(&exit) {
        if findings.is_empty() {
            Status::Pass
        } else {
            problems.push(format!(
                "{gate} exited {exit} (pass) but its report has {} finding(s)",
                findings.len()
            ));
            Status::Error
        }
    } else if codes.block.contains(&exit) {
        Status::Block
    } else {
        problems.push(format!("{gate} exited {exit}, which the config does not list for it"));
        Status::Error
    };
    Report {
        gate: gate.to_string(),
        status,
        findings,
        problems,
        notes: vec![],
    }
}

/// Several reports from one gate (one per lockfile): any error is an error, else any block blocks.
#[must_use]
pub fn combine(gate: &str, reports: Vec<Report>) -> Report {
    let status = if reports.iter().any(|r| r.status == Status::Error) {
        Status::Error
    } else if reports.iter().any(|r| r.status == Status::Block) {
        Status::Block
    } else {
        Status::Pass
    };
    let mut findings = Vec::new();
    let mut problems = Vec::new();
    let mut notes = Vec::new();
    for report in reports {
        findings.extend(report.findings);
        problems.extend(report.problems);
        notes.extend(report.notes);
    }
    Report {
        gate: gate.to_string(),
        status,
        findings,
        problems,
        notes,
    }
}

/// A finding for an entry whose fields can't be read: the raw entry is the message, never dropped.
#[must_use]
pub fn raw_finding(tool: &str, raw: &Value) -> Finding {
    Finding {
        tool: tool.to_string(),
        rule: "unreadable".into(),
        path: String::new(),
        line: None,
        message: raw.to_string(),
    }
}
