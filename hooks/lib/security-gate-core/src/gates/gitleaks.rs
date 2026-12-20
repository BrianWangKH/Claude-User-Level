//! Secret scan through gitleaks. The gate materialises the content it scans itself: it copies that content into a flat
//! directory under its scratch directory (numbered files only) and runs `gitleaks dir` on that directory. gitleaks
//! never sees a repository or a caller's tree. File names are scanned too: each input adds one numbered file listing
//! its paths, one per line. Two inputs:
//!
//! - a commit range (`run`): every blob a commit of the range adds or changes (blobs are the ones `git cat-file`
//!   prints, each distinct blob once), the whole raw object of every commit the range enumerates (headers and
//!   message, one file each, reported as `commit <sha>`), and one names file listing every distinct path those
//!   commits add or change (reported as `commit range file names`). A range is `<a>..<b>` or a single `<rev>` (all
//!   history reachable from it);
//! - paths (`run_paths`): every regular file under each given path (a file, or a directory tree), read as it is and
//!   reported under its original path, plus one more file per given path listing those original paths (scanned too,
//!   reported as `<given path> file names`). No path may go through a symlink in any component.
//!
//! The run writes a JSON array of leaks to a report file; the exit code decides pass or block. Nothing the
//! scanned content holds can change the rules or suppress a leak: see `execute`.

use super::{block_code, invoke_in, missing_items, Need};
use crate::report::{decide, raw_finding, Finding, Report, Status};
use crate::skip::for_missing;
use crate::{validate, Context, Outcome};
use crate::gates::input::{self, Input, Materialised, Origin};
use serde_json::Value;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

const GATE: &str = "gitleaks";

/// The directory name of the flat copy under the gate's scratch directory.
const SCAN_DIR: &str = "scan";

/// The fields of a leak entry that never hold secret text. `Match`, `Secret` and `Line` (the matched line)
/// are not in it, so the raw fallback of an unreadable entry can't carry a secret.
const SAFE_FIELDS: [&str; 10] = [
    "RuleID",
    "Description",
    "File",
    "StartLine",
    "EndLine",
    "StartColumn",
    "EndColumn",
    "Commit",
    "Fingerprint",
    "SymlinkFile",
];

/// The flat copy gitleaks scans: file number `i` (its name in `dir`) holds the content of every origin in `origins[i]`.
struct Flat {
    dir: PathBuf,
    origins: Vec<Vec<Origin>>,
}

/// `gitleaks` over a commit range of a repository: every blob the range adds or changes, and every commit object.
pub fn run(ctx: &Context, repo: &Path, range: &str) -> Outcome {
    if let Err(problem) = input::check_range(range).and(validate::plain_arg("repo", &repo.display().to_string())) {
        return Report::error(GATE, problem).into();
    }
    let repo = match absolute(repo) {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    scanned(ctx, |scan| input::materialise(ctx, &Input::Range { repo: &repo, range }, scan, true))
}

/// `gitleaks` over the given paths: every regular file under each of them, each reported under its original path
/// (the given path joined with the file's relative path). A symlink, socket, fifo, device, missing or unreadable
/// path is an error.
pub fn run_paths(ctx: &Context, paths: &[PathBuf]) -> Outcome {
    if paths.is_empty() {
        return Report::error(GATE, "no path given".into()).into();
    }
    for path in paths {
        if let Err(problem) = validate::plain_arg("path", &path.display().to_string()).and_then(|()| input::reject_links(path))
        {
            return Report::error(GATE, problem).into();
        }
    }
    scanned(ctx, |scan| input::materialise(ctx, &Input::Paths(paths), scan, true))
}

/// Materialises the content into a fresh scan directory, scans that directory and removes it, on every path.
/// Problems found while materialising stop the run before gitleaks starts: the gate returns error.
fn scanned(ctx: &Context, materialise: impl FnOnce(&Path) -> Result<Materialised, String>) -> Outcome {
    let scan = ctx.scratch.join(SCAN_DIR);
    let _ = fs::remove_dir_all(&scan);
    let report = match fs::create_dir_all(&scan)
        .map_err(|e| format!("can't create {} ({e})", scan.display()))
        .and_then(|()| materialise(&scan))
    {
        Ok(Materialised { origins, problems, .. }) if problems.is_empty() => {
            let flat = Flat {
                dir: scan.clone(),
                origins,
            };
            execute(ctx, &flat)
        }
        Ok(Materialised { problems, .. }) => Report {
            gate: GATE.into(),
            status: Status::Error,
            findings: vec![],
            problems,
            notes: vec![],
        }
        .into(),
        Err(problem) => Report::error(GATE, problem).into(),
    };
    let _ = fs::remove_dir_all(&scan);
    report
}

/// Runs `gitleaks dir` over the flat copy: the report flags, the pinned flags, then the copy's path. Reads the report
/// the tool wrote.
///
/// Pinned, so the scanned content can't decide its own result:
/// - `--config` is the home's rules file (a `.gitleaks.toml` in the scanned content is never read),
/// - `--ignore-gitleaks-allow` drops inline `gitleaks:allow` comments,
/// - `--gitleaks-ignore-path` names a file under the scratch directory that never exists.
///
/// The tool's working directory is the scratch directory, which holds no ignore file: gitleaks reads a
/// `.gitleaksignore` from the working directory whatever `--gitleaks-ignore-path` says (checked with the real binary),
/// so the empty scratch directory closes that way too. Verified with the real gitleaks 8.30.1: a `.gitleaksignore` in
/// the scanned path or in the working directory suppresses a leak; the flat copy and the pins close both.
fn execute(ctx: &Context, flat: &Flat) -> Outcome {
    // Not installed (the engine, or the rules file) is a skip: the copy is not scanned at all, and no report says it was.
    let mut missing = match missing_items(ctx, &[Need::Engine("gitleaks")]) {
        Ok(missing) => missing,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    match ctx.config.gitleaks_config_absent() {
        Ok(true) => missing.push(("rules", ctx.config.gitleaks_config_setting())),
        Ok(false) => {}
        Err(problem) => return Report::error(GATE, problem).into(),
    }
    if let Some(skipped) = for_missing(ctx.config, GATE, &missing) {
        return skipped;
    }
    let block = match block_code(ctx, GATE) {
        Ok(code) => code,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let rules = match ctx.config.gitleaks_config() {
        Ok(path) => path,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let report_path = ctx.scratch.join("gitleaks-report.json");
    let _ = fs::remove_file(&report_path);
    let no_ignore_file = ctx.scratch.join("no-gitleaksignore");
    let mut args = vec!["dir".to_string(), "--no-banner".to_string()];
    args.extend(
        [
            "--report-format".to_string(),
            "json".to_string(),
            "--report-path".to_string(),
            report_path.display().to_string(),
            "--exit-code".to_string(),
            block.to_string(),
            "--config".to_string(),
            rules.display().to_string(),
            "--ignore-gitleaks-allow".to_string(),
            "--gitleaks-ignore-path".to_string(),
            no_ignore_file.display().to_string(),
        ],
    );
    args.extend(["--".to_string(), flat.dir.display().to_string()]);
    let output = match invoke_in(ctx, "gitleaks", args, vec![], None, Some(ctx.scratch.to_path_buf())) {
        Ok(output) => output,
        Err(problem) => return Report::error(GATE, problem).into(),
    };
    let mut problems = Vec::new();
    let mut findings = Vec::new();
    match fs::read_to_string(&report_path) {
        Err(e) => problems.push(format!(
            "gitleaks wrote no readable report at {} ({e})",
            report_path.display()
        )),
        Ok(text) => match serde_json::from_str::<Value>(&text) {
            Ok(Value::Array(entries)) => {
                for entry in &entries {
                    findings.extend(entry_findings(entry, flat, &mut problems));
                }
            }
            Ok(Value::Null) => {}
            _ => problems.push("gitleaks report is not a JSON array".into()),
        },
    }
    let _ = fs::remove_file(&report_path);
    decide(GATE, output.exit_code, &ctx.config.exit_codes(GATE), findings, problems).into()
}

/// The origins of the file gitleaks reported, when it is a file of the flat copy (`<dir>/<number>` or `<number>`).
fn origins_of<'a>(file: &str, flat: &'a Flat) -> Option<&'a [Origin]> {
    let path = Path::new(file);
    let parent = path.parent()?;
    if parent != flat.dir.as_path() && !parent.as_os_str().is_empty() {
        return None;
    }
    let name = path.file_name()?.to_str()?;
    let number: usize = name.parse().ok()?;
    if number.to_string() != name {
        return None;
    }
    flat.origins.get(number).map(Vec::as_slice)
}

/// The findings of one leak. Only the rule, file, line and description are used: a gitleaks entry also carries the
/// secret text (`Match`, `Secret`, and `Line` with the whole matched line), which must never be copied into a
/// finding. A leak in a file that maps to no path is a problem (the gate errors), never a finding with a number.
fn entry_findings(entry: &Value, flat: &Flat, problems: &mut Vec<String>) -> Vec<Finding> {
    let rule = entry.get("RuleID").and_then(Value::as_str);
    let file = entry.get("File").and_then(Value::as_str);
    let (Some(rule), Some(file)) = (rule, file) else {
        return vec![raw_finding(GATE, &safe_fields(entry))];
    };
    let line = entry.get("StartLine").and_then(Value::as_i64);
    let description = entry.get("Description").and_then(Value::as_str).unwrap_or(rule);
    match origins_of(file, flat) {
        Some(origins) => origins
            .iter()
            .map(|origin| Finding {
                tool: GATE.into(),
                rule: rule.into(),
                path: origin.path.clone(),
                line,
                message: match &origin.commit {
                    Some(commit) => format!("{description} (commit {commit})"),
                    None => description.into(),
                },
            })
            .collect(),
        None => {
            problems.push(format!(
                "gitleaks reported {rule} in a file the gate did not materialise: the report can't be mapped back to a path"
            ));
            vec![]
        }
    }
}

/// The entry with only the fields in `SAFE_FIELDS`, for a finding that can't be read. Every other field
/// is dropped, not just the known secret ones, because gitleaks may add fields that hold matched text.
fn safe_fields(entry: &Value) -> Value {
    let Some(map) = entry.as_object() else {
        return Value::Null;
    };
    let kept = map
        .iter()
        .filter(|(key, _)| SAFE_FIELDS.contains(&key.as_str()))
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect();
    Value::Object(kept)
}

/// A path as an absolute one, so the tool (run in the scratch directory) resolves it the same way.
fn absolute(path: &Path) -> Result<PathBuf, String> {
    if path.is_absolute() {
        return Ok(path.to_path_buf());
    }
    env::current_dir()
        .map(|dir| dir.join(path))
        .map_err(|e| format!("can't read the current directory ({e})"))
}
