//! Rust lint with clippy. Output format checked against `cargo check --help` (cargo clippy takes the same options):
//! `--message-format json` prints one JSON object per line; `reason` is `compiler-message` (a diagnostic, its
//! `message.level`, `message.code.code` and primary span) or `build-finished` (last line, with `success`).
//!
//! What the run pins, so the checked crate cannot loosen it: `--locked` (the crate's lock is used as it is), `--offline`,
//! `--all-targets` (tests are code too), our lint flags after `--` at `-F` (forbid: an in-source `allow` is an error,
//! not a silence), `CLIPPY_CONF_DIR` set to a scratch directory that holds the gate's clippy.toml rendered with the
//! configured limits (cognitive complexity, function lines, parameters; the crate's `clippy.toml` is never read) and
//! `CARGO_TARGET_DIR` set to a
//! scratch directory (the checked repository's `target/` is never written).

use crate::config::CLIPPY_TEMPLATE;
use crate::{invoke, judge, placeholder_values, plain_paths, render_rule, Context, Scratch, ToolRun, CLIPPY_PLACEHOLDERS, Outcome};
use crate::skip::installed;
use gate_runner_core::report::{Finding, Report};
use serde_json::Value;
use std::path::Path;

const GATE: &str = "clippy";

/// `cargo clippy --manifest-path <m> --message-format json --offline --locked --all-targets -- <lint flags>`
#[must_use]
pub fn run(ctx: &Context, manifest: &Path) -> Outcome {
    let checked = [manifest.to_path_buf()];
    if let Err(problem) = plain_paths("manifest", &checked) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "cargo") {
        return outcome;
    }
    let template_dir = match ctx.config.gate_dir() {
        Ok(dir) => dir,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let scratch = match Scratch::new("clippy") {
        Ok(scratch) => scratch,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let values = placeholder_values(ctx.config);
    if let Err(problem) = render_rule(&template_dir.join(CLIPPY_TEMPLATE), &scratch.path().join("clippy.toml"), &CLIPPY_PLACEHOLDERS, &values) {
        return Report::error(GATE, problem).into();
    }
    let mut args = vec![
        "clippy".to_string(),
        "--manifest-path".to_string(),
        manifest.display().to_string(),
        "--message-format".to_string(),
        "json".to_string(),
        "--offline".to_string(),
        "--locked".to_string(),
        "--all-targets".to_string(),
        "--".to_string(),
    ];
    args.extend(ctx.config.clippy_flags().iter().cloned());
    let env = vec![
        ("CLIPPY_CONF_DIR".to_string(), scratch.path().display().to_string()),
        ("CARGO_TARGET_DIR".to_string(), scratch.path().join("target").display().to_string()),
    ];
    let run = ToolRun { env, scratch: Some(scratch.path()), ..ToolRun::new("cargo", args, &checked) };
    let output = match invoke(ctx, &run) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let (findings, problems) = read_lines(&output.stdout);
    judge(ctx, GATE, &output, findings, problems)
}

/// The findings and the problems of clippy's JSON lines (one object per line, the last one `build-finished`).
fn read_lines(stdout: &str) -> (Vec<Finding>, Vec<String>) {
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    let mut finished = false;
    for line in stdout.lines().filter(|l| !l.trim().is_empty()) {
        match serde_json::from_str::<Value>(line) {
            Ok(value) => match value.get("reason").and_then(Value::as_str) {
                Some("compiler-message") => findings.extend(diagnostic(&value["message"])),
                Some("build-finished") => finished = true,
                _ => {}
            },
            Err(e) => problems.push(format!("clippy output line is not JSON ({e})")),
        }
    }
    if !finished {
        problems.push("clippy output has no build-finished line".into());
    }
    // An in-source allow of a lint our flags forbid (-F warnings, -F clippy::unwrap_used, ...) is reported by rustc
    // as forbidden_lint_groups. That is an attempt to loosen our rules: an error, whatever the exit code says.
    if let Some(attempt) = findings.iter().find(|f| f.rule == "forbidden_lint_groups") {
        problems.push(format!(
            "an in-source allow tried to loosen a forbidden lint (forbidden_lint_groups: {})",
            attempt.message
        ));
    }
    (findings, problems)
}

/// A diagnostic at error or warning level becomes a finding; notes and help lines are attached to those.
fn diagnostic(message: &Value) -> Option<Finding> {
    let level = message.get("level").and_then(Value::as_str)?;
    if level != "error" && level != "warning" {
        return None;
    }
    let text = message.get("message").and_then(Value::as_str).unwrap_or("").to_string();
    let rule = message
        .pointer("/code/code")
        .and_then(Value::as_str)
        .unwrap_or("unknown")
        .to_string();
    let primary = message
        .get("spans")
        .and_then(Value::as_array)
        .and_then(|spans| spans.iter().find(|s| s.get("is_primary").and_then(Value::as_bool) == Some(true)));
    Some(Finding {
        tool: GATE.into(),
        rule,
        path: primary
            .and_then(|s| s.get("file_name"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .into(),
        line: primary.and_then(|s| s.get("line_start")).and_then(Value::as_i64),
        message: text,
    })
}
