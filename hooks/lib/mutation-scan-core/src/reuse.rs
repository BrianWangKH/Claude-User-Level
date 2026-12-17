//! The rescan reuse: a mutant whose file content, file,
//! line, kind, original and replacement match a result of a previous `run` keeps that outcome and is not run again. Any
//! doubt runs it: a previous file that is not a run's result is an error (never a pass), a timeout is never reused, a
//! survived result is never reused (a survivor is sent back to be fixed, so only a rerun shows it is fixed), and
//! matching results that disagree are run again. The mutated file's content is what the key holds. A caught mutant also
//! needs its catching tests unchanged: the test files its run recorded (`test_files`, each with its sha256) must all still
//! exist with the same content. A result with no `test_files` (an older run) is therefore never reused as caught.

use crate::input::read_json;
use crate::mutant::Mutant;
use crate::outcome::Outcome;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::Path;

/// One result of a previous run: the fields the reuse key needs (`run` writes them in every result).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Previous {
    pub file: String,
    pub line: usize,
    pub kind: String,
    pub original: String,
    pub replacement: String,
    /// The mutated file's sha256 (lowercase hex) when the previous scan ran it.
    pub sha256: String,
    pub outcome: Outcome,
    /// The test files that ran for this mutant (repo-relative) with their sha256 when it was judged. Empty when the run
    /// recorded none (an older run, or a run that could not list its test files): such a caught mutant is not reused.
    pub test_files: Vec<TestFile>,
}

/// A test file of a run, with the sha256 (lowercase hex) of its content when the run judged the mutant.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TestFile {
    pub file: String,
    pub sha256: String,
}

/// A result kept from a previous run: its outcome and the test files it recorded (carried into this run's result).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Kept {
    pub outcome: Outcome,
    pub test_files: Vec<TestFile>,
}

/// The results of a previous run's JSON file (its `results` list). An unreadable, invalid or foreign file is an error.
pub fn read(path: &Path) -> Result<Vec<Previous>, String> {
    let value = read_json(path)?;
    from_json(&value).map_err(|problem| format!("{}: {problem}", path.display()))
}

/// The results of a run document (the `results` list of `run`'s report).
pub fn from_json(value: &Value) -> Result<Vec<Previous>, String> {
    let results = value
        .get("results")
        .and_then(Value::as_array)
        .ok_or("is not a run's result: it has no results list")?;
    results
        .iter()
        .enumerate()
        .map(|(index, item)| previous(item).map_err(|problem| format!("result {index}: {problem}")))
        .collect()
}

fn previous(item: &Value) -> Result<Previous, String> {
    let text = |key: &str| {
        item.get(key)
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| format!("{key} must be a string"))
    };
    let line = item
        .get("line")
        .and_then(Value::as_u64)
        .and_then(|n| usize::try_from(n).ok())
        .filter(|n| *n >= 1)
        .ok_or("line must be a whole number of 1 or more")?;
    let outcome = match text("outcome")?.as_str() {
        "caught" => Outcome::Caught,
        "survived" => Outcome::Survived,
        "invalid" => Outcome::Invalid,
        "timeout" => Outcome::Timeout,
        other => return Err(format!("outcome {other:?} is not one of caught, survived, invalid, timeout")),
    };
    let sha256 = text("sha256")?;
    if !is_hash(&sha256) {
        return Err("sha256 must be 64 lowercase hex digits".to_string());
    }
    Ok(Previous {
        file: text("file")?,
        line,
        kind: text("kind")?,
        original: text("original")?,
        replacement: text("replacement")?,
        sha256,
        outcome,
        test_files: test_files(item)?,
    })
}

/// The `test_files` of a result: absent in an older run (none recorded), else a list of {file, sha256}.
fn test_files(item: &Value) -> Result<Vec<TestFile>, String> {
    let Some(value) = item.get("test_files") else {
        return Ok(Vec::new());
    };
    let entries = value.as_array().ok_or("test_files must be a list")?;
    entries
        .iter()
        .map(|entry| {
            let file = entry.get("file").and_then(Value::as_str).ok_or("a test file must have a file name")?;
            let sha256 = entry.get("sha256").and_then(Value::as_str).ok_or("a test file must have its sha256")?;
            if !is_hash(sha256) {
                return Err(format!("test file {file:?}: sha256 must be 64 lowercase hex digits"));
            }
            Ok(TestFile { file: file.to_string(), sha256: sha256.to_string() })
        })
        .collect()
}

/// A sha256 as `run` writes it: 64 lowercase hex digits.
fn is_hash(text: &str) -> bool {
    text.len() == 64 && text.chars().all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c))
}

/// The JSON of a result's test files, as `run` writes them in each result.
pub fn test_files_json(files: &[TestFile]) -> Value {
    Value::Array(files.iter().map(|test| json!({"file": test.file, "sha256": test.sha256})).collect())
}

/// The outcome this mutant keeps from `previous`, or None when it must run. `sha256` is the mutated file's content now,
/// `current` the sha256 of each test file now (a file that is gone or unreadable has no entry). Every matching result
/// must agree, a timeout is never kept, a survivor is never kept (it runs again, so a fix is shown by a rerun), and a
/// caught one is kept only when its catching tests are all unchanged (`catchers_unchanged`).
pub fn reuse(previous: &[Previous], mutant: &Mutant, sha256: &str, current: &BTreeMap<String, String>) -> Option<Kept> {
    let matching: Vec<&Previous> = previous
        .iter()
        .filter(|item| {
            item.file == mutant.file
                && item.line == mutant.line
                && item.kind == mutant.op
                && item.original == mutant.original
                && item.replacement == mutant.mutated
                && item.sha256 == sha256
        })
        .collect();
    let first = matching.first()?;
    if matches!(first.outcome, Outcome::Timeout | Outcome::Survived) || matching.iter().any(|item| item.outcome != first.outcome) {
        return None;
    }
    if first.outcome == Outcome::Caught && !matching.iter().all(|item| catchers_unchanged(item, current)) {
        return None;
    }
    Some(Kept { outcome: first.outcome, test_files: first.test_files.clone() })
}

/// Whether a caught result's catching tests are all still there with the content it recorded. No recorded test file
/// is no proof, so the mutant runs again.
fn catchers_unchanged(item: &Previous, current: &BTreeMap<String, String>) -> bool {
    !item.test_files.is_empty()
        && item.test_files.iter().all(|test| current.get(&test.file).is_some_and(|hash| *hash == test.sha256))
}
