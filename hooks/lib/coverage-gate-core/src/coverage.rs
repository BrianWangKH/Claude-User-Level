//! Coverage report parsing (qg_common.parseLcov, qg_common.parseGoCover): {repo-relative path: {line: hits}}.

use crate::text::{join, normpath, py_int, py_isspace, relpath, splitlines, InputError};
use regex::Regex;
use std::collections::BTreeMap;

/// Hits per executable line of one file.
pub type LineHits = BTreeMap<usize, i128>;
/// The whole report, keyed by repo-relative path.
pub type Coverage = BTreeMap<String, LineHits>;

/// Parses an LCOV report (`SF:`, `DA:<line>,<hits>`, `end_of_record`). A relative `SF:` is relative to `cwd`, or to
/// `root` when cwd is None or empty. Both `root` and an absolute `cwd` must be absolute. A DA line number that is
/// negative or beyond usize is kept out of the map: no changed line can ever match it.
pub fn parse_lcov(text: &str, root: &str, cwd: Option<&str>) -> Result<Coverage, InputError> {
    let mut cover = Coverage::new();
    let mut path: Option<String> = None;
    for line in splitlines(text) {
        if let Some(sf) = line.strip_prefix("SF:") {
            let sf = sf.trim_matches(py_isspace);
            let base = cwd.filter(|c| !c.is_empty()).unwrap_or(root);
            let absolute = if sf.starts_with('/') {
                sf.to_string()
            } else {
                join(base, sf)
            };
            let relative = relpath(&absolute, root)?;
            cover.entry(relative.clone()).or_default();
            path = Some(relative);
        } else if let (Some(rest), Some(current)) = (line.strip_prefix("DA:"), path.as_ref()) {
            let fields: Vec<&str> = rest.split(',').take(2).collect();
            let [number, hits] = fields.as_slice() else {
                return Err(InputError(format!(
                    "LCOV DA line without a hit count: {line:?}"
                )));
            };
            let number = py_int(number).ok_or_else(|| {
                InputError(format!("LCOV line number is not an integer: {number:?}"))
            })?;
            let hits = py_int(hits)
                .ok_or_else(|| InputError(format!("LCOV hit count is not an integer: {hits:?}")))?;
            if let Ok(number) = usize::try_from(number) {
                cover
                    .entry(current.clone())
                    .or_default()
                    .insert(number, hits);
            }
        } else if line == "end_of_record" {
            path = None;
        }
    }
    Ok(cover)
}

/// Parses a Go coverprofile (`mode:` line, then `<import path>/<file>:<l1>.<c1>,<l2>.<c2> <stmts> <count>`). The import
/// path is mapped to the repo through `module` (the go.mod module line) and `module_rel` (the module directory relative
/// to the repo root, "" for the root). A block ending at column 1 does not cover its last line.
pub fn parse_go_cover(text: &str, module: &str, module_rel: &str) -> Result<Coverage, InputError> {
    let block = Regex::new(r"^(.+):(\d+)\.(\d+),(\d+)\.(\d+) (\d+) (\d+)$")
        .map_err(|e| InputError(format!("Go coverprofile pattern: {e}")))?;
    let prefix = format!("{module}/");
    let mut cover = Coverage::new();
    for line in splitlines(text) {
        let Some(caps) = block.captures(line.trim_matches(py_isspace)) else {
            continue;
        };
        let Some(file) = caps[1].strip_prefix(&prefix) else {
            continue;
        };
        let path = normpath(&join(module_rel, file));
        let lines = cover.entry(path).or_default();
        let number = |i: usize| -> Result<i128, InputError> {
            py_int(&caps[i]).ok_or_else(|| {
                InputError(format!(
                    "Go coverprofile number is not an integer: {line:?}"
                ))
            })
        };
        let (first, last_line, last_col, count) = (number(2)?, number(4)?, number(5)?, number(7)?);
        let last = if last_col > 1 {
            last_line
        } else {
            last_line - 1
        };
        for n in first..=last.max(first) {
            if let Ok(n) = usize::try_from(n) {
                let hits = lines.entry(n).or_insert(0);
                *hits = (*hits).max(count);
            }
        }
    }
    Ok(cover)
}
