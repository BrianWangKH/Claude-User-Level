//! Python lint with ruff. Output format checked against `ruff check --help`: `--output-format json` (a JSON array
//! of violations, each with `code`, `message`, `filename` and `location.row`). Rules checked in RULES-CHECKED.md.
//!
//! `lint-gate ruff` runs `run_changed`: the findings the change brings, judged against the own check's diff base (the
//! flow mode and the target record, static-gate-core `change_base`), so a file's history does not hold a change that
//! touches it. A finding blocks when it is on a line the change added or edited, in a file the base does not have, or not
//! on the base version of its file at the line it was (`baseline`). The base versions are linted with the same rendered
//! rule file, from copies in a scratch directory under the same names. With findings, a diff base that can't be found, a
//! base version that can't be read and a base run that fails are each an error, never a pass. A run with no finding is a
//! pass whatever the base: nothing is left to compare.

use crate::baseline::new_findings;
use crate::skip::installed;
use crate::{
    invoke, judge, placeholder_values, plain_paths, render_rule, Context, Outcome, Scratch, ToolRun, LINE_LENGTH_PLACEHOLDER,
    PARAMS_PLACEHOLDER,
};
use gate_runner_core::report::{raw_finding, Finding, Report, Status};
use serde_json::Value;
use static_gate_core::gate::{change_base, BaseFile, ChangeBase, LineMap};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

const GATE: &str = "ruff";
/// The file name the rendered rule file gets in the run's scratch directory.
const RULE_FILE: &str = "ruff.toml";
/// The placeholders of the ruff rule template: the parameter-count and the line-length limit.
const RULE_PLACEHOLDERS: [&str; 2] = [PARAMS_PLACEHOLDER, LINE_LENGTH_PLACEHOLDER];
/// The directory of the base copies in the base run's scratch directory.
const BASE_COPIES: &str = "base";
/// How many characters of the base commit a note shows.
const SHOWN_COMMIT_CHARS: usize = 12;

/// `ruff check --config <rendered rule file> --output-format json <target>...`: every finding of the targets.
#[must_use]
pub fn run(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    if let Err(problem) = plain_paths("target", targets) {
        return Report::error(GATE, problem).into();
    }
    if let Err(outcome) = installed(ctx, GATE, "ruff") {
        return outcome;
    }
    match Scratch::new("ruff") {
        Ok(scratch) => lint(ctx, targets, &scratch),
        Err(problem) => Report::error(GATE, problem).into(),
    }
}

/// What `lint-gate ruff` reports: the findings of `run` that the change brings (module doc). A pass, a skip and an error
/// of `run` are its own.
#[must_use]
pub fn run_changed(ctx: &Context, targets: &[PathBuf]) -> Outcome {
    match run(ctx, targets) {
        Outcome::Ran(report) if report.status == Status::Block => match only_new(ctx, targets, report.findings) {
            Ok(report) => report.into(),
            Err(problem) => Report::error(GATE, format!("the findings can't be judged against the diff base: {problem}")).into(),
        },
        other => other,
    }
}

/// One ruff run over `targets` with the rule file rendered into `scratch`, which the tool may write.
fn lint(ctx: &Context, targets: &[PathBuf], scratch: &Scratch) -> Outcome {
    let template = match ctx.config.ruff_rule_file() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    // The rule file holds the parameter-count and line-length limits (`quality.params_max`, `quality.line_length_max`):
    // the gate's tool gets a copy rendered with them.
    let rule_file = scratch.path().join(RULE_FILE);
    if let Err(problem) = render_rule(&template, &rule_file, &RULE_PLACEHOLDERS, &placeholder_values(ctx.config)) {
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
    let run = ToolRun { scratch: Some(scratch.path()), ..ToolRun::new(GATE, args, targets) };
    let output = match invoke(ctx, &run) {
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
    judge(ctx, GATE, &output, findings, problems)
}

/// Findings, each with its place in ruff's order.
type Placed = Vec<(usize, Finding)>;

/// A file of the change with findings that its base version has too: its path there, and the findings in their order.
struct OldFile {
    base_path: String,
    text: String,
    lines: LineMap,
    findings: Placed,
}

/// The report of the findings (in ruff's order) that the change brings, and a note of how many it does not count.
fn only_new(ctx: &Context, targets: &[PathBuf], findings: Vec<Finding>) -> Result<Report, String> {
    let directory = targets[0].parent().filter(|dir| !dir.as_os_str().is_empty()).unwrap_or(Path::new("."));
    let change = change_base(directory)?;
    let (mut kept, old_files) = split_by_base(&change, findings)?;
    let mut not_counted = 0;
    if !old_files.is_empty() {
        let mut on_base = lint_base(ctx, &old_files)?;
        for file in old_files {
            let base = on_base.remove(&file.base_path).unwrap_or_default();
            let current: Vec<Finding> = file.findings.iter().map(|(_, finding)| finding.clone()).collect();
            for (new, one) in new_findings(&current, &base, &file.lines).into_iter().zip(file.findings) {
                if new {
                    kept.push(one);
                } else {
                    not_counted += 1;
                }
            }
        }
    }
    kept.sort_by_key(|(index, _)| *index);
    let findings: Vec<Finding> = kept.into_iter().map(|(_, finding)| finding).collect();
    let status = if findings.is_empty() { Status::Pass } else { Status::Block };
    let shown: String = change.base.chars().take(SHOWN_COMMIT_CHARS).collect();
    let notes = (not_counted > 0)
        .then(|| format!("ruff: {not_counted} finding(s) that the diff base {shown} already has on lines the change did not touch are not counted"))
        .into_iter()
        .collect();
    Ok(Report { gate: GATE.into(), status, findings, problems: Vec::new(), notes })
}

/// The findings that are new whatever the base says (no file or line, or a file the base does not have), each with its
/// place in ruff's order, and the files whose base version decides.
fn split_by_base(change: &ChangeBase, findings: Vec<Finding>) -> Result<(Placed, Vec<OldFile>), String> {
    let mut kept = Vec::new();
    let mut by_file: BTreeMap<String, Placed> = BTreeMap::new();
    for (index, finding) in findings.into_iter().enumerate() {
        if finding.path.is_empty() || finding.line.is_none() {
            kept.push((index, finding));
            continue;
        }
        let Some(path) = inside(&change.root, Path::new(&finding.path)) else {
            return Err(format!("{} is not a file of the checkout {}", finding.path, change.root.display()));
        };
        by_file.entry(path).or_default().push((index, finding));
    }
    let mut old_files = Vec::new();
    for (path, findings) in by_file {
        match change.file(&path)? {
            BaseFile::New => kept.extend(findings),
            BaseFile::Old { path: base_path, text, lines } => old_files.push(OldFile { base_path, text, lines, findings }),
        }
    }
    Ok((kept, old_files))
}

/// The path of the file at `path` relative to the checkout `root` (a canonical path), its own name kept (a symlink is
/// not followed), or None when it is outside the checkout.
fn inside(root: &Path, path: &Path) -> Option<String> {
    let full = if path.is_absolute() { path.to_path_buf() } else { std::env::current_dir().ok()?.join(path) };
    let directory = fs::canonicalize(full.parent()?).ok()?;
    let relative = directory.join(full.file_name()?);
    relative.strip_prefix(root).ok()?.to_str().map(str::to_owned)
}

/// The findings of the base versions of `files`, by base path: one ruff run over copies of them, each under its base path
/// in a scratch directory, with the same rendered rule file.
fn lint_base(ctx: &Context, files: &[OldFile]) -> Result<BTreeMap<String, Vec<Finding>>, String> {
    let scratch = Scratch::new("ruff-base")?;
    let copies = scratch.path().join(BASE_COPIES);
    let mut targets = Vec::new();
    for file in files {
        let copy = copies.join(&file.base_path);
        let made = copy.parent().map_or(Ok(()), fs::create_dir_all).and_then(|()| fs::write(&copy, &file.text));
        made.map_err(|e| format!("the base copy {} can't be written ({e})", copy.display()))?;
        targets.push(copy);
    }
    targets.sort();
    targets.dedup();
    let report = match lint(ctx, &targets, &scratch) {
        Outcome::Ran(report) if report.status != Status::Error => report,
        Outcome::Ran(report) => return Err(format!("the base versions can't be linted: {}", report.problems.join("; "))),
        Outcome::Skipped(skipped) => return Err(format!("the base versions were not linted: {}", skipped.warning)),
    };
    let canonical = fs::canonicalize(&copies).unwrap_or_else(|_| copies.clone());
    let mut found: BTreeMap<String, Vec<Finding>> = BTreeMap::new();
    for finding in report.findings {
        let path = Path::new(&finding.path);
        let base_path = path.strip_prefix(&copies).or_else(|_| path.strip_prefix(&canonical)).ok().and_then(Path::to_str);
        let Some(base_path) = base_path.map(str::to_owned) else {
            return Err(format!("a finding of the base run names no base copy: {} ({})", finding.path, finding.message));
        };
        found.entry(base_path).or_default().push(finding);
    }
    Ok(found)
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
