//! Go lint with golangci-lint. Output format assumed from golangci-lint v2's documented JSON output (not run here,
//! unverified): `--output.json.path=stdout` prints one JSON object with `Issues` (an array, or null when there are none);
//! each issue has `FromLinter`, `Text` and `Pos` (`Filename`, `Line`). The rule template is rendered with the configured
//! cognitive-complexity limit into a scratch directory and passed with `--config`, so the module's own .golangci config
//! is never read. The run is in the module directory on `./...`.
//! Known gap (unverified): golangci-lint honours `//nolint` comments in the checked code; the gate has no flag to switch
//! that off from config.

use crate::{invoke, judge, placeholder_values, plain_paths, render_rule, Context, Scratch, ToolRun, LIMIT_PLACEHOLDER, Outcome};
use crate::skip::installed;
use gate_runner_core::report::{raw_finding, Finding, Report};
use serde_json::Value;
use std::ffi::OsStr;
use std::path::Path;

const GATE: &str = "golangci-lint";

/// `golangci-lint run <golangci_flags> --config <rendered rule file> ./...`, run in the directory of the `go.mod` given.
pub fn run(ctx: &Context, manifest: &Path) -> Outcome {
    if let Err(problem) = plain_paths("manifest", &[manifest.to_path_buf()]) {
        return Report::error(GATE, problem).into();
    }
    if manifest.file_name() != Some(OsStr::new("go.mod")) {
        return Report::error(GATE, format!("manifest {} is not a go.mod", manifest.display())).into();
    }
    let dir = match manifest.parent().filter(|d| !d.as_os_str().is_empty()) {
        Some(dir) => dir.to_path_buf(),
        None => return Report::error(GATE, format!("manifest {} has no directory part", manifest.display())).into(),
    };
    if let Err(outcome) = installed(ctx, GATE, "golangci-lint") {
        return outcome;
    }
    let template = match ctx.config.golangci_rule_file() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let scratch = match Scratch::new("golangci") {
        Ok(scratch) => scratch,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let rule_file = scratch.path().join("golangci.yml");
    let values = placeholder_values(ctx.config);
    if let Err(problem) = render_rule(&template, &rule_file, &[LIMIT_PLACEHOLDER], &values) {
        return Report::error(GATE, problem).into();
    }
    let mut args = vec!["run".to_string()];
    args.extend(ctx.config.golangci_flags().iter().cloned());
    args.push("--config".into());
    args.push(rule_file.display().to_string());
    args.push("./...".into());
    // Its own cache; the default one is in the home, which the run can't write.
    let cache = scratch.path().join("cache").display().to_string();
    let checked = [manifest.to_path_buf()];
    let run = ToolRun {
        env: vec![("GOLANGCI_LINT_CACHE".to_string(), cache)],
        working_dir: Some(dir),
        scratch: Some(scratch.path()),
        ..ToolRun::new(GATE, args, &checked)
    };
    let output = match invoke(ctx, &run) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => match value.get("Issues") {
            Some(Value::Array(items)) => findings = items.iter().map(finding).collect(),
            Some(Value::Null) => {}
            _ => problems.push("golangci-lint output has no Issues list".into()),
        },
        Err(e) => problems.push(format!("golangci-lint output is not JSON ({e})")),
    }
    judge(ctx, GATE, &output, findings, problems)
}

fn finding(item: &Value) -> Finding {
    let linter = item.get("FromLinter").and_then(Value::as_str);
    let text = item.get("Text").and_then(Value::as_str);
    match (linter, text) {
        (Some(linter), Some(text)) => Finding {
            tool: GATE.into(),
            rule: linter.into(),
            path: item.pointer("/Pos/Filename").and_then(Value::as_str).unwrap_or("").into(),
            line: item.pointer("/Pos/Line").and_then(Value::as_i64),
            message: text.into(),
        },
        _ => raw_finding(GATE, item),
    }
}
