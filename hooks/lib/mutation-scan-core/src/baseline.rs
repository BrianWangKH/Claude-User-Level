//! The contexts baseline of a language with "select": the tests run once
//! under coverage with per-test contexts, measuring the directories of the mutated files only, then the project's Python
//! runs the helper (qg_cov_contexts.py, copied into the slot's directory) that reads the coverage data. A baseline that
//! gives no usable contexts is not an error: the run falls back to the whole test command and says why. A run the
//! sandbox could not make, or a helper output that is not the helper's JSON, is an error.

use crate::command::SelectSpec;
use crate::contexts::Contexts;
use crate::invoke::{fill, Slot};
use crate::outcome::NOT_STARTED;
use gate_runner_core::runner::{Invocation, Output, RunError};
use gate_runner_core::sandbox::Policy;
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

/// The executor of a run: the gate sandbox in production, an injected one in tests.
pub type Execute<'a> = dyn Fn(&Invocation, &Policy) -> Result<Output, RunError> + Sync + 'a;

/// The baseline's result: the contexts, or the reason the selection can't be used (the fallback note's reason).
#[derive(Debug, PartialEq)]
pub enum Found {
    Contexts(Contexts),
    NotUsed(String),
}

/// The contexts baseline in the slot's copy (unmutated). `files` are the mutated files with their mutated lines; `workers`
/// is what the sandbox grant gave the run (the {workers} of select.pytest and select.python).
pub fn baseline(
    slot: &Slot,
    spec: &SelectSpec,
    helper: &Path,
    files: &BTreeMap<String, BTreeSet<usize>>,
    workers: u64,
    execute: &Execute,
) -> Result<Found, String> {
    let out = slot.dir.join("out");
    fs::create_dir_all(&out).map_err(|e| format!("{} can't be created ({e})", out.display()))?;
    let data = out.join(".coverage");
    let env = vec![("COVERAGE_FILE".to_string(), data.display().to_string())];

    let mut argv = fill(&spec.pytest, slot.copy, workers)?;
    argv.push(format!("--rootdir={}", slot.command_dir()));
    argv.extend(["--cov-branch", "--cov-context=test", "--cov-report="].map(String::from));
    argv.extend(measured_dirs(files, &slot.command.cwd).into_iter().map(|dir| format!("--cov={dir}")));
    let (invocation, policy) = slot.invocation(&argv, env, workers)?;
    if let Some(reason) = passed(execute(&invocation, &policy), "its context run")? {
        return Ok(Found::NotUsed(reason));
    }

    read_contexts(slot, spec, helper, files, workers, execute, slot.copy)
}

/// Read the earlier coverage database only through the same sandboxed helper as the baseline.
pub fn saved(
    slot: &Slot, spec: &SelectSpec, helper: &Path, files: &BTreeMap<String, BTreeSet<usize>>,
    workers: u64, execute: &Execute, saved: &Path,
) -> Result<Found, String> {
    let out = slot.dir.join("out");
    fs::create_dir_all(&out).map_err(|e| e.to_string())?;
    fs::copy(saved.join("data"), out.join(".coverage")).map_err(|e| e.to_string())?;
    let root = fs::read_to_string(saved.join("root")).map_err(|e| e.to_string())?;
    let found = read_contexts(slot, spec, helper, files, workers, execute, Path::new(&root))?;
    if let Found::Contexts(ref contexts) = found {
        if !contexts.includes(files) {
            return Ok(Found::NotUsed("coverage does not include all mutant lines".into()));
        }
    }
    Ok(found)
}

fn read_contexts(
    slot: &Slot, spec: &SelectSpec, helper: &Path, files: &BTreeMap<String, BTreeSet<usize>>,
    workers: u64, execute: &Execute, root: &Path,
) -> Result<Found, String> {
    let out = slot.dir.join("out");
    let data = out.join(".coverage");
    let env = vec![("COVERAGE_FILE".to_string(), data.display().to_string())];
    let helper_copy = slot.dir.join("qg_cov_contexts.py");
    fs::copy(helper, &helper_copy).map_err(|e| format!("{} can't be copied ({e})", helper.display()))?;
    let want = slot.dir.join("want.json");
    let report = out.join("contexts.json");
    let wanted: BTreeMap<&String, Vec<usize>> = files.iter().map(|(file, lines)| (file, lines.iter().copied().collect())).collect();
    let want_json = json!({"root": root.display().to_string(), "files": wanted});
    fs::write(&want, want_json.to_string()).map_err(|e| format!("{} can't be written ({e})", want.display()))?;
    let mut helper_argv = fill(&spec.python, slot.copy, workers)?;
    helper_argv.push(helper_copy.display().to_string());
    helper_argv.push(data.display().to_string());
    helper_argv.push(want.display().to_string());
    helper_argv.push(report.display().to_string());
    let (invocation, policy) = slot.invocation(&helper_argv, env, workers)?;
    if let Some(reason) = passed(execute(&invocation, &policy), "reading coverage contexts")? {
        return Ok(Found::NotUsed(reason));
    }
    if !report.is_file() {
        return Ok(Found::NotUsed("reading coverage contexts: no report was written".to_string()));
    }
    let text = fs::read_to_string(&report).map_err(|e| format!("{} can't be read ({e})", report.display()))?;
    let value: Value = serde_json::from_str(&text).map_err(|e| format!("{} is not valid JSON ({e})", report.display()))?;
    let contexts = Contexts::from_json(&value).map_err(|problem| format!("{}: {problem}", report.display()))?;
    if !contexts.has_test_contexts() {
        return Ok(Found::NotUsed("the coverage data holds no per-test contexts (pytest-cov 7.1+ needed)".to_string()));
    }
    Ok(Found::Contexts(contexts))
}

/// The directories coverage measures: the mutated files' directories relative to the command's cwd, sorted and unique;
/// "." when there are none (never an empty target list, which would measure nothing).
pub fn measured_dirs(files: &BTreeMap<String, BTreeSet<usize>>, cwd: &str) -> Vec<String> {
    let dirs: BTreeSet<String> = files
        .keys()
        .map(|file| relative_dir(file.rsplit_once('/').map_or("", |(dir, _)| dir), cwd))
        .collect();
    if dirs.is_empty() {
        vec![".".to_string()]
    } else {
        dirs.into_iter().collect()
    }
}

/// The path of `dir` relative to `base` (both repo-relative, "" the root), as os.path.relpath gives it.
pub fn relative_dir(dir: &str, base: &str) -> String {
    let base_parts = parts(base);
    let dir_parts = parts(dir);
    let common = base_parts.iter().zip(&dir_parts).take_while(|(a, b)| a == b).count();
    let mut out: Vec<&str> = vec![".."; base_parts.len() - common];
    out.extend(&dir_parts[common..]);
    if out.is_empty() {
        ".".to_string()
    } else {
        out.join("/")
    }
}

fn parts(path: &str) -> Vec<&str> {
    path.split('/').filter(|part| !part.is_empty() && *part != ".").collect()
}

/// The verdict of a run that must pass: None when it exits 0, else the reason it did not (a fallback). A run the sandbox
/// could not start for another reason is an error.
fn passed(result: Result<Output, RunError>, what: &str) -> Result<Option<String>, String> {
    match result {
        Ok(output) if output.exit_code == 0 => Ok(None),
        Ok(output) => {
            let tail: Vec<&str> = output.stdout.lines().chain(output.stderr.lines()).collect();
            let last = tail.iter().rev().take(2).rev().copied().collect::<Vec<&str>>().join(" | ");
            Ok(Some(format!("{what} failed (exit {}: {last})", output.exit_code)))
        }
        Err(RunError::Start(message)) if message.contains(NOT_STARTED) => Ok(Some(format!("{what} didn't start ({message})"))),
        Err(RunError::Timeout) => Ok(Some(format!("{what} timed out"))),
        Err(RunError::Killed) => Ok(Some(format!("{what} was killed"))),
        Err(RunError::Start(message)) | Err(RunError::Input(message)) => Err(format!("{what}: {message}")),
    }
}

#[cfg(test)]
mod tests {
    use super::relative_dir;

    #[test]
    fn relative_dir_is_os_path_relpath_for_repo_paths() {
        assert_eq!(relative_dir("", ""), ".");
        assert_eq!(relative_dir("src/a", ""), "src/a");
        assert_eq!(relative_dir("src/a", "src"), "a");
        assert_eq!(relative_dir("", "src"), "..");
        assert_eq!(relative_dir("other", "src/hooks"), "../../other");
    }
}
