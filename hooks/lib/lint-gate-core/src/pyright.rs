//! Python type check with pyright. Output format assumed from pyright's CLI reference (not run here, unverified):
//! `--outputjson` prints one JSON object with `generalDiagnostics`; each has `file`, `severity`, `message`, `rule` and
//! `range.start.line` (0-based, so the report adds 1). The rule file is passed with `--project`, so the checked tree's
//! pyrightconfig.json or pyproject.toml is never read. Any diagnostic (error, warning or information) is a finding;
//! pyright exits 0 on warnings, so a warning with a pass exit is an error (fail closed).

use crate::{invoke, judge, plain_paths, Context, Outcome, ToolRun};
use crate::skip::{installed, python_env};
use gate_runner_core::report::{raw_finding, Finding, Report};
use serde_json::Value;
use std::path::PathBuf;

const GATE: &str = "pyright";

/// `pyright <pyright_flags> --project <rule file> <target>...`
pub fn run(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    if let Err(problem) = plain_paths("target", targets) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "pyright") {
        return outcome;
    }
    if let Err(outcome) = python_env(ctx, GATE) {
        return outcome;
    }
    let rule_file = match ctx.config.pyright_rule_file() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut args: Vec<String> = ctx.config.pyright_flags().to_vec();
    args.push("--project".into());
    args.push(rule_file.display().to_string());
    args.extend(targets.iter().map(|t| t.display().to_string()));
    let run = ToolRun { rule_files: vec![rule_file], ..ToolRun::new(GATE, args, targets) };
    let output = match invoke(ctx, &run) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => match value.get("generalDiagnostics").and_then(Value::as_array) {
            Some(items) => findings = items.iter().map(finding).collect(),
            None => problems.push("pyright output has no generalDiagnostics list".into()),
        },
        Err(e) => problems.push(format!("pyright output is not JSON ({e})")),
    }
    judge(ctx, GATE, &output, findings, problems)
}

fn finding(item: &Value) -> Finding {
    let path = item.get("file").and_then(Value::as_str);
    let message = item.get("message").and_then(Value::as_str);
    match (path, message) {
        (Some(path), Some(message)) => Finding {
            tool: GATE.into(),
            rule: item.get("rule").and_then(Value::as_str).unwrap_or("unknown").into(),
            path: path.into(),
            line: item.pointer("/range/start/line").and_then(Value::as_i64).map(|l| l + 1),
            message: message.into(),
        },
        _ => raw_finding(GATE, item),
    }
}
