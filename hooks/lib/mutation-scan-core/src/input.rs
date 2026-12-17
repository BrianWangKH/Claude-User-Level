//! Reading the JSON files the plan takes as input, and the repo's files it mutates.

use crate::mutant::Mutant;
use serde_json::Value;
use std::fs;
use std::path::{Component, Path, PathBuf};

/// A JSON file; an unreadable or invalid one is an error that names it.
pub fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| format!("{}: can't be read ({e})", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))
}

/// A repo-relative path: plain components only. An absolute path or one with a `..` part is an error (nothing outside
/// the repo is read or written).
pub fn checked_relative(relative: &str) -> Result<PathBuf, String> {
    let plain = Path::new(relative).components().all(|c| matches!(c, Component::Normal(_)));
    if relative.is_empty() || !plain {
        return Err(format!("{relative:?} is not a path inside the repo"));
    }
    Ok(PathBuf::from(relative))
}

/// The text of a file of the repo, by its repo-relative path (checked_relative).
pub fn repo_text(repo: &Path, relative: &str) -> Result<String, String> {
    let path = repo.join(checked_relative(relative)?);
    fs::read_to_string(&path).map_err(|e| format!("{}: can't be read ({e})", path.display()))
}

/// The mutants of a plan file (the --out document of `plan`): its `mutants` list, each read by Mutant::from_json.
pub fn read_plan(path: &Path) -> Result<Vec<Mutant>, String> {
    let value = read_json(path)?;
    let list = value
        .get("mutants")
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{}: has no mutants list", path.display()))?;
    list.iter()
        .enumerate()
        .map(|(index, item)| Mutant::from_json(item).map_err(|p| format!("{}: mutant {index}: {p}", path.display())))
        .collect()
}
