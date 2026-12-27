//! Vulnerability scan of lockfiles against the offline OSV store (never downloads).

use super::input::{self, Input, Wanted};
use super::{fresh_store, invoke, missing_items, Need};
use crate::report::{decide, raw_finding, Finding, Report};
use crate::skip::for_missing;
use crate::{Context, Outcome};
use serde_json::Value;

const GATE: &str = "osv";

/// osv-scanner over the lockfiles of `input` (a `names` filter keeps the files of those names; None keeps every file).
/// Each lockfile is read by its own name, from its staged copy; findings report the original paths.
/// Not installed (the engine, or the OSV store) is a skip; a present store that is stale is an error.
pub fn run(ctx: &Context, input: &Input, names: Option<&[String]>) -> Outcome {
    let staged = match input::stage(ctx, GATE, input, &Wanted::Lists(names)) {
        Ok(staged) => staged,
        Err(problems) => return input::staging_failed(GATE, problems).into(),
    };
    if staged.items().is_empty() {
        return input::no_input(GATE).into();
    }
    let missing = match missing_items(ctx, &[Need::Engine("osv_scanner"), Need::Database("osv_db")]) {
        Ok(missing) => missing,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let store = match fresh_store(ctx, "osv_db", "osv_db") {
        Ok(store) => store,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut args: Vec<String> = ["scan", "source", "--offline-vulnerabilities", "--format", "json"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    for item in staged.items() {
        args.push("-L".into());
        args.push(item.file.display().to_string());
    }
    // osv-scanner keeps its offline DB in a `osv-scalibr` directory under this variable's value, so the variable is the
    // store's parent (the store is `.../osv-scalibr`; its .synced-at marker stays inside the store).
    // The freshness marker is checked inside the store, so the store must be the very directory osv-scanner reads.
    if store.file_name().and_then(|n| n.to_str()) != Some("osv-scalibr") {
        return Report::error(
            GATE,
            format!("security_gate.stores.osv_db {} must be a directory named osv-scalibr", store.display()),
        )
        .into();
    }
    let cache_dir = store.parent().unwrap_or(&store).to_path_buf();
    let env = vec![(
        "OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY".to_string(),
        cache_dir.display().to_string(),
    )];
    let output = match invoke(ctx, "osv_scanner", args, env) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => match value.get("results").and_then(Value::as_array) {
            Some(results) => {
                for result in results {
                    for finding in result_findings(result) {
                        findings.extend(input::to_origins(&staged, finding, &mut problems));
                    }
                }
            }
            None => problems.push("osv output has no results array".into()),
        },
        Err(e) => problems.push(format!("osv output is not JSON ({e})")),
    }
    decide(GATE, output.exit_code, &ctx.config.exit_codes(GATE), findings, problems).into()
}

fn result_findings(result: &Value) -> Vec<Finding> {
    let path = result.pointer("/source/path").and_then(Value::as_str);
    let Some(packages) = result.get("packages").and_then(Value::as_array) else {
        return vec![raw_finding("osv-scanner", result)];
    };
    let mut out = Vec::new();
    for package in packages {
        let name = package.pointer("/package/name").and_then(Value::as_str);
        let version = package.pointer("/package/version").and_then(Value::as_str);
        let vulns = package.get("vulnerabilities").and_then(Value::as_array);
        let (Some(path), Some(name), Some(version), Some(vulns)) = (path, name, version, vulns) else {
            out.push(raw_finding("osv-scanner", package));
            continue;
        };
        for vuln in vulns {
            match vuln.get("id").and_then(Value::as_str) {
                Some(id) => out.push(Finding {
                    tool: "osv-scanner".into(),
                    rule: id.into(),
                    path: path.into(),
                    line: None,
                    message: format!("{name}@{version}"),
                }),
                None => out.push(raw_finding("osv-scanner", vuln)),
            }
        }
    }
    out
}
