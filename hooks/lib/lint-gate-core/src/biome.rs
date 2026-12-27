//! TS/JS lint with Biome (`biome lint`, lint rules only, no formatter). Output format assumed from Biome's CLI reference
//! (not run here, unverified): `--reporter=json` prints one JSON object with a `diagnostics` array; each entry has
//! `category` (the rule, e.g. `lint/correctness/noUnusedVariables`), `description` and `location` (`path` as an object
//! with `file` in Biome 2 or a plain string in Biome 1; `span` as byte offsets into `sourceCode`).
//! The config is the gate's rule template (`biome_rule_file`, named biome.json) rendered with the configured
//! cognitive-complexity limit into a scratch directory, which is passed with `--config-path`, so the checked tree's
//! biome.json or biome.jsonc is never read.

use crate::{invoke, judge, placeholder_values, plain_paths, render_rule, Context, Scratch, ToolRun, LIMIT_PLACEHOLDER, Outcome};
use crate::skip::installed;
use gate_runner_core::report::{raw_finding, Finding, Report};
use serde_json::Value;
use std::path::PathBuf;

const GATE: &str = "biome";

/// `biome lint <biome_flags> --config-path <scratch dir holding the rendered biome.json> <target>...`
pub fn run(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    if let Err(problem) = plain_paths("target", targets) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "biome") {
        return outcome;
    }
    let template = match ctx.config.biome_rule_template() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let scratch = match Scratch::new("biome") {
        Ok(scratch) => scratch,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let values = placeholder_values(ctx.config);
    if let Err(problem) = render_rule(&template, &scratch.path().join("biome.json"), &[LIMIT_PLACEHOLDER], &values) {
        return Report::error(GATE, problem).into();
    }
    let mut args = vec!["lint".to_string()];
    args.extend(ctx.config.biome_flags().iter().cloned());
    args.push("--config-path".into());
    args.push(scratch.path().display().to_string());
    args.extend(targets.iter().map(|t| t.display().to_string()));
    let run = ToolRun { scratch: Some(scratch.path()), ..ToolRun::new(GATE, args, targets) };
    let output = match invoke(ctx, &run) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => match value.get("diagnostics").and_then(Value::as_array) {
            Some(items) => findings = items.iter().map(finding).collect(),
            None => problems.push("biome output has no diagnostics array".into()),
        },
        Err(e) => problems.push(format!("biome output is not JSON ({e})")),
    }
    judge(ctx, GATE, &output, findings, problems)
}

fn finding(item: &Value) -> Finding {
    let Some(message) = item.get("description").and_then(Value::as_str) else {
        return raw_finding(GATE, item);
    };
    let location = item.get("location");
    let path = location
        .and_then(|l| l.get("path"))
        .and_then(|p| p.as_str().or_else(|| p.get("file").and_then(Value::as_str)));
    Finding {
        tool: GATE.into(),
        rule: item.get("category").and_then(Value::as_str).unwrap_or("unknown").into(),
        path: path.unwrap_or("").into(),
        line: location.and_then(line_of),
        message: message.into(),
    }
}

/// The 1-based line of a span start, counted in `sourceCode` (both assumed as Biome documents them, unverified).
/// The pieces that `split` on newlines gives before the start are the newlines plus one, so the count is the line.
fn line_of(location: &Value) -> Option<i64> {
    let start = usize::try_from(location.pointer("/span/0")?.as_u64()?).ok()?;
    let source = location.get("sourceCode")?.as_str()?.as_bytes();
    if start > source.len() {
        return None;
    }
    i64::try_from(source[..start].split(|&b| b == b'\n').count()).ok()
}
