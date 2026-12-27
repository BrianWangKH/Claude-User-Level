//! Static-analysis scan with the rule paths from config: `semgrep scan --json --error`.
//! Not installed (the engine, or any rule path with nothing at it) is a skip: semgrep never runs on a partial rule set.

use super::input::{self, Input, Staged, Wanted};
use super::{invoke, missing_items, Need};
use crate::report::{decide, raw_finding, Finding, Report};
use crate::skip::for_missing;
use crate::{Context, Outcome};
use serde_json::Value;

const GATE: &str = "semgrep";

pub fn run(ctx: &Context, input: &Input) -> Outcome {
    let absent_rules = match ctx.config.semgrep_rules_absent() {
        Ok(absent) => absent,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let staged = match input::stage(ctx, GATE, input, &Wanted::Sources) {
        Ok(staged) => staged,
        Err(problems) => return input::staging_failed(GATE, problems).into(),
    };
    if staged.items().is_empty() {
        return noted(input::no_input(GATE), &staged).into();
    }
    let mut missing = match missing_items(ctx, &[Need::Engine("semgrep")]) {
        Ok(missing) => missing,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    for rule in &absent_rules {
        missing.push(("rules", ctx.config.rule_setting(rule)));
    }
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let rules = match ctx.config.semgrep_rules() {
        Ok(rules) => rules,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut args: Vec<String> = [
        "scan",
        "--metrics=off",
        "--disable-version-check",
        "--json",
        "--error",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    // Semgrep defaults to per-rule timeouts. Zero disables both its per-rule limit and the threshold that stops
    // checking a file after repeated rule timeouts.
    args.extend(["--timeout".into(), "0".into(), "--timeout-threshold".into(), "0".into()]);
    for rule in rules {
        args.push("--config".into());
        args.push(rule);
    }
    args.push("--".into());
    args.push(staged.dir().display().to_string());
    let env = vec![("SEMGREP_ENABLE_VERSION_CHECK".to_string(), "0".to_string())];
    let output = match invoke(ctx, "semgrep", args, env) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => {
            match value.get("errors").and_then(Value::as_array) {
                Some(errors) => problems.extend(errors.iter().map(|e| format!("semgrep error: {e}"))),
                None => problems.push("semgrep output has no errors array".into()),
            }
            match value.get("results").and_then(Value::as_array) {
                Some(results) => {
                    for result in results {
                        findings.extend(input::to_origins(&staged, result_finding(result), &mut problems));
                    }
                }
                None => problems.push("semgrep output has no results array".into()),
            }
        }
        Err(e) => {
            let stderr = if output.stderr.is_empty() {
                "<empty>"
            } else {
                output.stderr.trim()
            };
            problems.push(format!("semgrep output is not JSON ({e}); stderr: {stderr}"));
        }
    }
    noted(decide(GATE, output.exit_code, &ctx.config.exit_codes(GATE), findings, problems), &staged).into()
}

/// The report with a note for every link semgrep did not read.
fn noted(mut report: Report, staged: &Staged) -> Report {
    report.notes.extend_from_slice(staged.notes());
    report
}

fn result_finding(result: &Value) -> Finding {
    let rule = result.get("check_id").and_then(Value::as_str);
    let path = result.get("path").and_then(Value::as_str);
    match (rule, path) {
        (Some(rule), Some(path)) => Finding {
            tool: "semgrep".into(),
            rule: rule.into(),
            path: path.into(),
            line: result.pointer("/start/line").and_then(Value::as_i64),
            message: result
                .pointer("/extra/message")
                .and_then(Value::as_str)
                .unwrap_or(rule)
                .into(),
        },
        _ => raw_finding("semgrep", result),
    }
}
