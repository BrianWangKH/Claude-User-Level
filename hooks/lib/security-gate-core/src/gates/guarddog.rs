//! Malicious-package scan of PyPI and npm packages. The scanners' sandbox has no network, so the packages of a uv.lock are
//! not fetched: the gate scans the installed wheels themselves (`driver.driver_wheels`), each matched to the lockfile by
//! SHA-256 (`scan_wheels`). A package that is installed here and has no such wheel is an error. Only GuardDog's source
//! rules run on a file; its metadata rules (a name close to a popular one, a maintainer's domain) need the registry.
//! A rule that names an ability (`guarddog_recorded_rule_prefixes`) is noted; any other blocks, unless a person approved it
//! for that very file (`guarddog_approved_wheels`).
//!
//! The registry scan (`run`: one package by name, and the packages of a package-lock.json): GuardDog degrades silently in three ways,
//! so each is checked: the top-packages list (typosquatting input) must be fresh before the run;
//! after it, `errors` must be empty, no stderr line may match a configured block pattern, and
//! `issues` must agree with the exit code.
//! Not installed (the engine, the lists store, or the list of the ecosystem) is a skip: a call over several
//! ecosystems is skipped as a whole when any of their lists is missing, so no package is scanned without its list.

use super::input::{self, Input, Wanted};
use super::{invoke, missing_items, Need};
use crate::freshness::check_list_timestamp;
use crate::lockfile::{self, Package};
use crate::report::{decide, Finding, Report, Status};
use crate::skip::{for_missing, Missing};
use crate::{validate, Context, Outcome};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

const GATE: &str = "guarddog";
/// The directory under the run's scratch directory that holds the wheels being scanned.
const WHEELS_DIR: &str = "wheels";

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
            // GuardDog lists every rule it ran; one that found nothing has an empty value.
            for (rule, detail) in results.iter().filter(|(_, detail)| !is_empty(detail)) {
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

fn is_empty(detail: &Value) -> bool {
    match detail {
        Value::Null => true,
        Value::Object(map) => map.is_empty(),
        Value::Array(list) => list.is_empty(),
        _ => false,
    }
}

/// One installed wheel, copied into the run's scratch directory (the only place the scanner can read it) and matched by
/// the hash of the copied bytes.
struct Wheel {
    sha256: String,
    file: PathBuf,
}

/// The installed wheels whose SHA-256 is in `wanted`, each copied into the scratch directory.
fn staged_wheels(ctx: &Context, wanted: &[&String]) -> Result<Vec<Wheel>, String> {
    let source = ctx.config.wheels()?;
    let target = ctx.scratch.join(WHEELS_DIR);
    std::fs::create_dir_all(&target).map_err(|e| format!("{} can't be created ({e})", target.display()))?;
    let unreadable = |path: &Path, e: std::io::Error| format!("{} can't be read ({e})", path.display());
    let mut found = Vec::new();
    for entry in std::fs::read_dir(&source).map_err(|e| unreadable(&source, e))? {
        let path = entry.map_err(|e| unreadable(&source, e))?.path();
        if path.extension().is_none_or(|extension| extension != "whl") {
            continue;
        }
        let bytes = std::fs::read(&path).map_err(|e| unreadable(&path, e))?;
        let sha256 = format!("{:x}", Sha256::digest(&bytes));
        if !wanted.contains(&&sha256) {
            continue;
        }
        let file = target.join(path.file_name().unwrap_or_default());
        std::fs::write(&file, &bytes).map_err(|e| format!("{} can't be written ({e})", file.display()))?;
        found.push(Wheel { sha256, file });
    }
    Ok(found)
}

/// The reports of the uv.lock packages: each installed wheel scanned as a file.
fn scan_wheels(ctx: &Context, packages: &[&Package]) -> Result<Vec<(String, Report)>, String> {
    let wanted: Vec<&String> = packages.iter().flat_map(|package| &package.wheels).collect();
    let wheels = staged_wheels(ctx, &wanted)?;
    let mut reports = Vec::new();
    for package in packages {
        let label = format!("{}@{}", package.name, package.version);
        let own: Vec<&Wheel> = wheels.iter().filter(|wheel| package.wheels.contains(&wheel.sha256)).collect();
        if own.is_empty() {
            let mut report = Report::error(GATE, format!("{label}: no installed wheel has a hash the lockfile lists for it"));
            if !package.installed_here {
                report = Report { status: Status::Pass, problems: vec![], ..report };
                report.notes.push(format!("{label}: not scanned, only another platform installs it"));
            }
            reports.push((label.clone(), report));
        }
        for wheel in own {
            reports.push((label.clone(), scan_wheel(ctx, wheel, &label)));
        }
    }
    Ok(reports)
}

fn scan_wheel(ctx: &Context, wheel: &Wheel, label: &str) -> Report {
    let mut args: Vec<String> =
        ["pypi", "scan", "--output-format", "json", "--exit-non-zero-on-finding", "--"].map(String::from).to_vec();
    args.push(wheel.file.display().to_string());
    // The top-packages lists serve the metadata rules only, so neither their age nor GuardDog's failed refresh of them
    // (guarddog_stderr_block_patterns) says anything about this scan.
    let output = match invoke(ctx, "guarddog", args, Vec::new()) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, format!("{label}: {problem}")),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match serde_json::from_str::<Value>(&output.stdout) {
        Ok(value) => read_report(&value, label, &mut findings, &mut problems),
        Err(e) => problems.push(format!("{label}: guarddog output is not JSON ({e})")),
    }
    accept(ctx, decide(GATE, output.exit_code, &ctx.config.exit_codes(GATE), findings, problems), &wheel.sha256, label)
}

/// A block whose every finding is only recorded or was approved for this file becomes a pass, and says so in its notes.
/// An error, and a block that names no finding, stay as they are.
fn accept(ctx: &Context, mut report: Report, sha256: &str, label: &str) -> Report {
    if report.status != Status::Block || report.findings.is_empty() {
        return report;
    }
    let mut kept = Vec::new();
    for mut finding in std::mem::take(&mut report.findings) {
        if ctx.config.is_recorded_rule(&finding.rule) {
            report.notes.push(format!("{label}: {} (recorded)", finding.rule));
        } else if ctx.config.is_approved(sha256, &finding.rule) {
            report.notes.push(format!("{label}: {} (approved for {sha256})", finding.rule));
        } else {
            finding.message = format!("{label} sha256 {sha256}: {}", finding.message);
            kept.push(finding);
        }
    }
    if kept.is_empty() {
        report.status = Status::Pass;
    }
    report.findings = kept;
    report
}

/// guarddog over the lockfiles of `input` (a `names` filter keeps the files of those names; None keeps every file): one
/// run per installed wheel of a uv.lock and per npm package a staged lockfile pins (each package once; the first lockfile that pins it is the one its
/// findings report). A lockfile that can't be read or parsed is an error for the whole call; none at all is a pass.
/// When the list of any ecosystem the lockfiles pin is not installed, the whole call is skipped and runs nothing.
pub fn run_lockfiles(ctx: &Context, input: &Input, names: Option<&[String]>) -> Outcome {
    let staged = match input::stage(ctx, GATE, input, &Wanted::Lists(names)) {
        Ok(staged) => staged,
        Err(problems) => return input::staging_failed(GATE, problems).into(),
    };
    if staged.items().is_empty() {
        return input::no_input(GATE).into();
    }
    let mut packages: BTreeMap<Package, String> = BTreeMap::new();
    for item in staged.items() {
        match lockfile::read_packages(&item.file) {
            Ok(found) => {
                for package in found {
                    packages.entry(package).or_insert_with(|| item.file.display().to_string());
                }
            }
            Err(problem) => return Report::error(GATE, problem).into(),
        }
    }
    let (wheels, remote): (Vec<&Package>, Vec<&Package>) = packages.keys().partition(|package| package.ecosystem == "pypi");
    let needs = if wheels.is_empty() { Ok(Vec::new()) } else { missing_items(ctx, &[Need::Engine("guarddog")]) };
    let mut missing: Missing = match needs {
        Ok(found) => found,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    for package in &remote {
        match self::missing(ctx, package.ecosystem) {
            Ok(found) => missing.extend(found),
            Err(problem) => return Report::error(GATE, problem).into(),
        }
    }
    missing.sort();
    missing.dedup();
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let lockfile_of: BTreeMap<String, &String> =
        packages.iter().map(|(package, path)| (format!("{}@{}", package.name, package.version), path)).collect();
    let mut reports = Vec::new();
    if !wheels.is_empty() {
        match scan_wheels(ctx, &wheels) {
            Ok(scanned) => reports.extend(scanned),
            Err(problem) => return Report::error(GATE, problem).into(),
        }
    }
    for package in remote {
        match run(ctx, package.ecosystem, &package.name, Some(&package.version)) {
            Outcome::Ran(report) => reports.push((format!("{}@{}", package.name, package.version), report)),
            skipped @ Outcome::Skipped(_) => return skipped,
        }
    }
    let reports = reports
        .into_iter()
        .map(|(label, mut report)| {
            let mut mapped = Vec::new();
            for mut finding in std::mem::take(&mut report.findings) {
                finding.path.clone_from(lockfile_of[&label]);
                mapped.extend(input::to_origins(&staged, finding, &mut report.problems));
            }
            report.findings = mapped;
            report
        })
        .collect();
    crate::report::combine(GATE, reports).into()
}
