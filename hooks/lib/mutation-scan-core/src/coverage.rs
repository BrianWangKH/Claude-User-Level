//! The coverage-gate report: {repo-relative path: {"<line>": hits}} (JSON keys are strings, so each line is parsed).

use crate::input::read_json;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::Path;

/// Path, then line number, then hits.
pub type Coverage = BTreeMap<String, BTreeMap<usize, f64>>;

pub fn read(path: &Path) -> Result<Coverage, String> {
    let value = read_json(path)?;
    let files = value
        .as_object()
        .ok_or_else(|| format!("{}: the top level must be an object of files", path.display()))?;
    files
        .iter()
        .map(|(file, lines)| Ok((file.clone(), file_lines(lines).map_err(|p| format!("{}: {file}: {p}", path.display()))?)))
        .collect()
}

fn file_lines(lines: &Value) -> Result<BTreeMap<usize, f64>, String> {
    let entries = lines.as_object().ok_or("the lines must be an object of hits")?;
    entries
        .iter()
        .map(|(line, hits)| {
            let number: usize = line.parse().map_err(|_| format!("line {line:?} is not a line number"))?;
            let hits = hits.as_f64().ok_or_else(|| format!("line {line} has no numeric hits"))?;
            Ok((number, hits))
        })
        .collect()
}
