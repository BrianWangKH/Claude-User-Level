//! TypeScript type check with `tsc --noEmit --strict`. tsc has no JSON output: each diagnostic is one line
//! `<file>(<line>,<col>): error TS<code>: <message>` with `--pretty false` (assumed from tsc's CLI, unverified here);
//! indented lines continue the previous message. Any other non-empty line is an unparsable output (an error).
//! The target files are given on the command line, and tsc ignores tsconfig.json when files are given there, so the
//! checked tree's tsconfig cannot switch strict off or change the checks; every option comes from `tsc_flags`.

use crate::{invoke, judge, plain_paths, Context, Outcome, ToolRun};
use crate::skip::{installed, node_modules};
use gate_runner_core::report::{Finding, Report};
use std::path::PathBuf;

const GATE: &str = "tsc";

/// `tsc <tsc_flags> <target>...`
#[must_use]
pub fn run(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    if let Err(problem) = plain_paths("target", targets) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "tsc") {
        return outcome;
    }
    if let Err(outcome) = node_modules(ctx, GATE, targets) {
        return outcome;
    }
    let mut args: Vec<String> = ctx.config.tsc_flags().to_vec();
    args.extend(targets.iter().map(|t| t.display().to_string()));
    let run = ToolRun::new(GATE, args, targets);
    let output = match invoke(ctx, &run) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let (findings, problems) = parse(&output.stdout);
    judge(ctx, GATE, &output, findings, problems)
}

/// The findings and the problems of tsc's text output.
#[must_use]
pub fn parse(text: &str) -> (Vec<Finding>, Vec<String>) {
    let mut findings: Vec<Finding> = Vec::new();
    let mut problems = Vec::new();
    for line in text.lines() {
        if line.trim().is_empty() || is_summary(line) {
            continue;
        }
        if let Some(finding) = diagnostic(line) {
            findings.push(finding);
            continue;
        }
        if line.starts_with(' ') || line.starts_with('\t') {
            if let Some(last) = findings.last_mut() {
                last.message.push('\n');
                last.message.push_str(line.trim());
                continue;
            }
        }
        problems.push(format!("tsc output line is not a diagnostic ({line:?})"));
    }
    (findings, problems)
}

/// The closing summary line (`Found 2 errors in 1 file.`), which carries no finding.
fn is_summary(line: &str) -> bool {
    line.starts_with("Found ") && line.contains(" error")
}

/// `<file>(<line>,<col>): error|warning TS<code>: <message>`; None for any other line.
fn diagnostic(line: &str) -> Option<Finding> {
    let sep = line.find("): ")?;
    let head = &line[..sep];
    let open = head.rfind('(')?;
    let (row, col) = head[open + 1..].split_once(',')?;
    let row: i64 = row.parse().ok()?;
    col.parse::<i64>().ok()?;
    let (kind, rest) = line[sep + 3..].split_once(' ')?;
    if kind != "error" && kind != "warning" {
        return None;
    }
    let (code, message) = rest.split_once(": ")?;
    if !code.starts_with("TS") {
        return None;
    }
    Some(Finding {
        tool: GATE.into(),
        rule: code.into(),
        path: head[..open].into(),
        line: Some(row),
        message: message.into(),
    })
}
