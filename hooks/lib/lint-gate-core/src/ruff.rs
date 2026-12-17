//! Python lint with ruff. Output format checked against `ruff check --help`: `--output-format json` (a JSON array
//! of violations, each with `code`, `message`, `filename` and `location.row`). Rules checked in RULES-CHECKED.md.

use crate::{invoke, judge, placeholder_values, plain_paths, render_rule, Context, Scratch, PARAMS_PLACEHOLDER, Outcome};
use crate::skip::installed;
use gate_runner_core::report::{raw_finding, Finding, Report};
use serde_json::Value;
use std::path::PathBuf;

const GATE: &str = "ruff";
/// The file name the rendered rule file gets in the run's scratch directory.
const RULE_FILE: &str = "ruff.toml";

/// `ruff check --config <rendered rule file> --output-format json <target>...`
pub fn run(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    if let Err(problem) = plain_paths("target", targets) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "ruff") {
        return outcome;
    }
    let template = match ctx.config.ruff_rule_file() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let scratch = match Scratch::new("ruff") {
        Ok(scratch) => scratch,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    // The rule file holds the parameter-count limit (`quality.params_max`): the gate's tool gets a copy rendered with it.
    let rule_file = scratch.path().join(RULE_FILE);
    if let Err(problem) = render_rule(&template, &rule_file, &[PARAMS_PLACEHOLDER], &placeholder_values(ctx.config)) {
        return Report::error(GATE, problem).into();
    }
    // `--ignore-noqa`: a `# noqa` comment in the checked code cannot silence a rule (checked: `ruff check --help`).
    // `--no-cache`: no cache directory is written into the checked tree.
    let mut args = vec![
        "check".to_string(),
        "--config".to_string(),
        rule_file.display().to_string(),
        "--output-format".to_string(),
        "json".to_string(),
        "--ignore-noqa".to_string(),
        "--no-cache".to_string(),
    ];
    args.extend(targets.iter().map(|t| t.display().to_string()));
    let output = match invoke(ctx, GATE, args, vec![]) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(Value::Array(items)) => findings = items.iter().map(finding).collect(),
        Ok(_) => problems.push("ruff output is not a JSON array".into()),
        Err(e) => problems.push(format!("ruff output is not JSON ({e})")),
    }
    judge(ctx, GATE, output.exit_code, findings, problems)
}

fn finding(item: &Value) -> Finding {
    let path = item.get("filename").and_then(Value::as_str);
    let message = item.get("message").and_then(Value::as_str);
    match (path, message) {
        (Some(path), Some(message)) => Finding {
            tool: GATE.into(),
            rule: item.get("code").and_then(Value::as_str).unwrap_or("unknown").into(),
            path: path.into(),
            line: item.pointer("/location/row").and_then(Value::as_i64),
            message: message.into(),
        },
        _ => raw_finding(GATE, item),
    }
}
