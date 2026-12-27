//! The guard file's mark on the facts: which changed files `.claude/guard-paths.json` names as test code or as the
//! config that decides how tests run. The CRAP and mutation gates judge no marked file; the static findings never read
//! the mark.
//!
//! The file is read as committed at the diff base, like the quality config, so a branch can't exempt its own code. The
//! shape and the matching are the role guard's (`driver/role_guard.py` `readGuard`): what a developer may not edit as a
//! test is what the gates leave out. That is why the paths are matched by related-tests-core (`scripts/path_patterns.py`'s
//! rule) and not by `path_match`, whose globs are not anchored at the start of the path.

use super::{git_bytes, Evaluation, GateRun, Map, Path, Value, GUARD_FILE};
use related_tests_core::{is_glob, path_matches};

/// The lists whose files are marked.
const GUARDED_KEYS: [&str; 2] = ["tests", "qaConfig"];
/// The list that is only checked for its shape, as the role guard does.
const SHARED_KEY: &str = "shared";

/// Sets each analysed file's `guarded`. Runs only on the `--facts` path. The error says what is wrong with the guard file.
pub(crate) fn attach_guarded(run: &mut GateRun, e: &Evaluation) -> std::result::Result<(), String> {
    let patterns = guarded_patterns(&e.root, &e.base).map_err(|error| format!("{GUARD_FILE} at the diff base: {error}"))?;
    for file in &mut run.files {
        file.guarded = patterns.iter().any(|pattern| path_matches(&file.path, pattern));
    }
    Ok(())
}

/// The patterns of the guard file at `base`, none when the base has no such file.
fn guarded_patterns(root: &Path, base: &str) -> std::result::Result<Vec<String>, String> {
    // ls-tree tells a missing file from one that can't be read: `git show` fails for both.
    let listed = git_bytes(root, &["ls-tree", "--name-only", base, "--", GUARD_FILE]).map_err(|e| e.to_string())?;
    if listed.is_empty() {
        return Ok(Vec::new());
    }
    let text = git_bytes(root, &["show", &format!("{base}:{GUARD_FILE}")]).map_err(|e| e.to_string())?;
    let value: Value = serde_json::from_slice(&text).map_err(|e| format!("not valid JSON: {e}"))?;
    let guard = value.as_object().ok_or("not a JSON object")?;
    entries(guard, SHARED_KEY)?;
    let mut patterns = Vec::new();
    for key in GUARDED_KEYS {
        patterns.extend(entries(guard, key)?);
    }
    Ok(patterns)
}

/// One list of the guard file; an absent or null key is empty.
fn entries(guard: &Map<String, Value>, key: &str) -> std::result::Result<Vec<String>, String> {
    let items = match guard.get(key) {
        None | Some(Value::Null) => return Ok(Vec::new()),
        Some(value) => value.as_array(),
    };
    items
        .and_then(|items| items.iter().map(entry).collect())
        .ok_or_else(|| format!("key {key:?} is not a list of non-empty strings"))
}

/// An entry as the role guard reads it (`role_guard.entry`): a plain one loses its trailing "/", a glob keeps it.
fn entry(item: &Value) -> Option<String> {
    let text = item.as_str().filter(|text| !text.trim().is_empty())?;
    Some(if is_glob(text) { text } else { text.trim_end_matches('/') }.to_owned())
}
