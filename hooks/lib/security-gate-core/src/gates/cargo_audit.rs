//! Advisory check of Cargo lockfiles against the offline advisory-db checkout: one run per lockfile.

use super::input::{self, Input, Wanted};
use super::{fresh_store, invoke, missing_items, Need};
use crate::report::{combine, decide, raw_finding, Finding, Report};
use crate::skip::for_missing;
use crate::{Context, Outcome};
use serde_json::Value;

const GATE: &str = "cargo-audit";

/// cargo-audit over the lockfiles of `input` (a `names` filter keeps the files of those names; None keeps every file),
/// one run per staged lockfile, read by its own name. Findings report the original paths.
/// Not installed (the engine, or the advisory-db checkout) is a skip; a present store that is stale is an error.
pub fn run(ctx: &Context, input: &Input, names: Option<&[String]>) -> Outcome {
    let staged = match input::stage(ctx, GATE, input, &Wanted::Lists(names)) {
        Ok(staged) => staged,
        Err(problems) => return input::staging_failed(GATE, problems).into(),
    };
    if staged.items().is_empty() {
        return input::no_input(GATE).into();
    }
    let missing = match missing_items(ctx, &[Need::Engine("cargo_audit"), Need::Database("advisory_db")]) {
        Ok(missing) => missing,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let store = match fresh_store(ctx, "advisory_db", "advisory_db") {
        Ok(store) => store,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let codes = ctx.config.exit_codes(GATE);
    let mut per_lockfile = Vec::new();
    for item in staged.items() {
        let args = vec![
            "audit".to_string(),
            "--no-fetch".to_string(),
            "--db".to_string(),
            store.display().to_string(),
            "--json".to_string(),
            "--file".to_string(),
            item.file.display().to_string(),
        ];
        let output = match invoke(ctx, "cargo_audit", args, vec![]) {
            Ok(output) => output,
            Err(problem) => return Report::error(GATE, problem).into(),
        };
        let mut problems = Vec::new();
        let mut findings = Vec::new();
        match serde_json::from_str::<Value>(&output.stdout) {
            Ok(value) => match value.pointer("/vulnerabilities/list").and_then(Value::as_array) {
                Some(list) => {
                    for entry in list {
                        for finding in advisory_finding(entry, &item.file.display().to_string()) {
                            findings.extend(input::to_origins(&staged, finding, &mut problems));
                        }
                    }
                }
                None => problems.push("cargo-audit output has no vulnerabilities list".into()),
            },
            Err(e) => problems.push(format!("cargo-audit output is not JSON ({e})")),
        }
        per_lockfile.push(decide(GATE, output.exit_code, &codes, findings, problems));
    }
    combine(GATE, per_lockfile).into()
}

fn advisory_finding(entry: &Value, lockfile: &str) -> Vec<Finding> {
    let id = entry.pointer("/advisory/id").and_then(Value::as_str);
    let title = entry.pointer("/advisory/title").and_then(Value::as_str);
    match id {
        Some(id) => vec![Finding {
            tool: "cargo-audit".into(),
            rule: id.into(),
            path: lockfile.to_string(),
            line: None,
            message: title.unwrap_or(id).into(),
        }],
        None => vec![raw_finding("cargo-audit", entry)],
    }
}
