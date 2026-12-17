//! Malicious-package scan of one PyPI or npm package. GuardDog degrades silently in three ways,
//! so each is checked: the top-packages list (typosquatting input) must be fresh before the run;
//! after it, `errors` must be empty, no stderr line may match a configured block pattern, and
//! `issues` must agree with the exit code.
//! Not installed (the engine, the lists store, or the list of the ecosystem) is a skip: a call over several
//! ecosystems is skipped as a whole when any of their lists is missing, so no package is scanned without its list.

use super::input::{self, Input};
use super::{invoke, missing_items, Need};
use crate::freshness::check_list_timestamp;
use crate::lockfile;
use crate::report::{decide, Finding, Report};
use crate::skip::{for_missing, Missing};
use crate::{validate, Context, Outcome};
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::PathBuf;

const GATE: &str = "guarddog";

pub fn run(ctx: &Context, ecosystem: &str, name: &str, version: Option<&str>) -> Outcome {
    let codes = ctx.config.exit_codes(GATE);
    if let Err(problem) = validate_inputs(ecosystem, name, version) {
        return Report::error(GATE, problem).into();
    }
    let missing = match missing(ctx, ecosystem) {
        Ok(missing) => missing,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let store = match prepare(ctx, ecosystem) {
        Ok(store) => store,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    // Options first; `--` then the package name, which GuardDog's parser takes as positional.
    let mut args = vec![ecosystem.to_string(), "scan".to_string()];
    if let Some(version) = version {
        args.push("--version".into());
        args.push(version.into());
    }
    args.extend(
        ["--output-format", "json", "--exit-non-zero-on-finding", "--"]
            .iter()
            .map(|s| s.to_string()),
    );
    args.push(name.into());
    let env = vec![(
        "GUARDDOG_TOP_PACKAGES_CACHE_LOCATION".to_string(),
        store.display().to_string(),
    )];
    let output = match invoke(ctx, "guarddog", args, env) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    for line in output.stderr.lines() {
        for pattern in ctx.config.stderr_block_patterns() {
            if line.contains(pattern.as_str()) {
                problems.push(format!("guarddog stderr matches block pattern {pattern:?}: {line}"));
            }
        }
    }
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => read_report(&value, name, &mut findings, &mut problems),
        Err(e) => problems.push(format!("guarddog output is not JSON ({e})")),
    }
    decide(GATE, output.exit_code, &codes, findings, problems).into()
}

fn validate_inputs(ecosystem: &str, name: &str, version: Option<&str>) -> Result<(), String> {
    validate::plain_arg("ecosystem", ecosystem)?;
    validate::plain_arg("name", name)?;
    if let Some(version) = version {
        validate::plain_arg("version", version)?;
    }
    Ok(())
}

/// What is not installed for one ecosystem's scan: the engine, the lists store, and the ecosystem's list in the store.
/// A list inside a store that is not installed is not checked (the store is the missing item).
fn missing(ctx: &Context, ecosystem: &str) -> Result<Missing, String> {
    let mut missing = missing_items(ctx, &[Need::Engine("guarddog"), Need::Database("guarddog_lists")])?;
    if ctx.config.store_absent("guarddog_lists")? {
        return Ok(missing);
    }
    let file = ctx.config.guarddog_list_file(ecosystem)?;
    let list = ctx.config.store("guarddog_lists")?.join(&file);
    match std::fs::symlink_metadata(&list) {
        Ok(_) => {}
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            missing.push(("database", format!("{} (security_gate.guarddog_list_files.{ecosystem})", list.display())));
        }
        Err(e) => return Err(format!("guarddog list {} can't be read ({e})", list.display())),
    }
    Ok(missing)
}

/// The list file's freshness and the store directory, for a scan that has its engine and list; the tool is never run
/// past these.
fn prepare(ctx: &Context, ecosystem: &str) -> Result<PathBuf, String> {
    ctx.config.tool("guarddog")?;
    let file = ctx.config.guarddog_list_file(ecosystem)?;
    let store = ctx.config.store("guarddog_lists")?;
    let list = store.join(file);
    match ctx.config.freshness("guarddog_lists")? {
        Some(limit) => check_list_timestamp(&list, limit, ctx.clock)?,
        None if list.is_file() => {}
        None => return Err(format!("list {} is not a file", list.display())),
    }
    Ok(store)
}

fn read_report(value: &Value, name: &str, findings: &mut Vec<Finding>, problems: &mut Vec<String>) {
    match value.get("errors") {
        Some(Value::Object(map)) if map.is_empty() => {}
        Some(Value::Array(list)) if list.is_empty() => {}
        Some(errors) => problems.push(format!("guarddog reported errors: {errors}")),
        None => problems.push("guarddog output has no errors field".into()),
    }
    let Some(issues) = value.get("issues").and_then(Value::as_u64) else {
        problems.push("guarddog output has no integer issues field".into());
        return;
    };
    match value.get("results") {
        None | Some(Value::Null) => {}
        Some(Value::Object(results)) => {
            for (rule, detail) in results {
                findings.push(Finding {
                    tool: "guarddog".into(),
                    rule: rule.clone(),
                    path: name.into(),
                    line: None,
                    message: detail.to_string(),
                });
            }
        }
        Some(other) => problems.push(format!("guarddog results is neither an object nor null: {other}")),
    }
    if issues > 0 && findings.is_empty() {
        findings.push(Finding {
            tool: "guarddog".into(),
            rule: "issues".into(),
            path: name.into(),
            line: None,
            message: format!("{issues} issue(s) reported"),
        });
    }
}

/// guarddog over the lockfiles of `input` (a `names` filter keeps the files of those names; None keeps every file): one
/// run per registry package a staged lockfile pins (each package once; the first lockfile that pins it is the one its
/// findings report). A lockfile that can't be read or parsed is an error for the whole call; none at all is a pass.
/// When the list of any ecosystem the lockfiles pin is not installed, the whole call is skipped and runs nothing.
pub fn run_lockfiles(ctx: &Context, input: &Input, names: Option<&[String]>) -> Outcome {
    let staged = match input::stage(ctx, GATE, input, names) {
        Ok(staged) => staged,
        Err(problems) => return input::staging_failed(GATE, problems).into(),
    };
    if staged.items().is_empty() {
        return input::no_input(GATE).into();
    }
    let mut packages = BTreeMap::new();
    for item in staged.items() {
        match lockfile::read_packages(&item.file) {
            Ok(found) => {
                for package in found {
                    packages
                        .entry((package.ecosystem, package.name, package.version))
                        .or_insert_with(|| item.file.display().to_string());
                }
            }
            Err(problem) => return Report::error(GATE, problem).into(),
        }
    }
    let mut missing: Missing = Vec::new();
    for (ecosystem, _, _) in packages.keys() {
        match self::missing(ctx, ecosystem) {
            Ok(found) => missing.extend(found),
            Err(problem) => return Report::error(GATE, problem).into(),
        }
    }
    missing.sort();
    missing.dedup();
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let mut reports = Vec::new();
    for ((ecosystem, name, version), lockfile_path) in &packages {
        let mut report = match run(ctx, ecosystem, name, Some(version)) {
            Outcome::Ran(report) => report,
            skipped @ Outcome::Skipped(_) => return skipped,
        };
        let mut problems = Vec::new();
        let mut mapped = Vec::new();
        for mut finding in std::mem::take(&mut report.findings) {
            finding.path = lockfile_path.clone();
            mapped.extend(input::to_origins(&staged, finding, &mut problems));
        }
        report.findings = mapped;
        report.problems.extend(problems);
        reports.push(report);
    }
    crate::report::combine(GATE, reports).into()
}
