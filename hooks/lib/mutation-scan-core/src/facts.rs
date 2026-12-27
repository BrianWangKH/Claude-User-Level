//! The `--facts` file of `lint-gate own --repo DIR --facts FILE` (static-gate-core gate/facts.rs writes it): the changed
//! and marked lines of each analysed file, and whether the repo's guard file names it. Only those fields are read; the
//! function fields are ignored.

use crate::input::read_json;
use serde_json::Value;
use std::collections::BTreeSet;
use std::path::Path;

pub struct FileFacts {
    pub path: String,
    pub language: String,
    pub changed_lines: BTreeSet<usize>,
    pub marked_lines: BTreeSet<usize>,
    /// The guard file names the file as test code: it gets no mutants.
    pub guarded: bool,
}

pub fn read(path: &Path) -> Result<Vec<FileFacts>, String> {
    let value = read_json(path)?;
    let files = value
        .get("files")
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{}: no files list", path.display()))?;
    files
        .iter()
        .enumerate()
        .map(|(index, file)| file_facts(file).map_err(|problem| format!("{}: files[{index}] {problem}", path.display())))
        .collect()
}

fn file_facts(file: &Value) -> Result<FileFacts, String> {
    let text = |key: &str| {
        file.get(key)
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| format!("{key} must be a string"))
    };
    Ok(FileFacts {
        path: text("path")?,
        language: text("language")?,
        changed_lines: line_set(file, "changed_lines")?,
        marked_lines: line_set(file, "marked_lines")?,
        guarded: guarded(file)?,
    })
}

/// Facts without the mark are from before it: the file is judged. Any other value is an error, never an exclusion.
fn guarded(file: &Value) -> Result<bool, String> {
    match file.get("guarded") {
        None => Ok(false),
        Some(value) => value.as_bool().ok_or_else(|| "guarded must be true or false".to_string()),
    }
}

fn line_set(file: &Value, key: &str) -> Result<BTreeSet<usize>, String> {
    let items = file
        .get(key)
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{key} must be a list"))?;
    items
        .iter()
        .map(|item| {
            item.as_u64()
                .and_then(|n| usize::try_from(n).ok())
                .ok_or_else(|| format!("{key} must hold line numbers"))
        })
        .collect()
}
