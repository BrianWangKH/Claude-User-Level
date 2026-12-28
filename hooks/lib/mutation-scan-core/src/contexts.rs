//! The pytest-contexts selection: which tests a mutant runs.
//! The coverage run records a context per executed line (pytest-cov's "<node id>|<phase>", "" for code run with no test);
//! the tests that executed a mutant's line are the ones it runs. A line no test touches runs its related test files
//! instead: the test files that follow the naming rule of its source file, and the test files whose text names it (the
//! related-tests-core rules, shared with the session tool), unioned. With no related test file the whole test command
//! runs. Everything here is pure: the contexts come from the helper's JSON, the tree is a list of repo-relative paths,
//! the text is passed in.

use serde_json::Value;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

pub use related_tests_core::{names_file, related_test_files, wildcard, Naming, Related};

/// The contexts of the executed lines: {repo-relative path: {line: contexts}}.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Contexts {
    files: BTreeMap<String, BTreeMap<usize, Vec<String>>>,
}

/// The tests that executed one line: the node ids of its test contexts (sorted, unique), and whether it also ran with no
/// test context (`partial`: a subprocess or import time, which no test context covers).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Touch {
    pub nodes: Vec<String>,
    pub partial: bool,
}

impl Contexts {
    pub fn includes(&self, files: &BTreeMap<String, std::collections::BTreeSet<usize>>) -> bool {
        files.iter().all(|(file, lines)| {
            self.files.get(file).is_some_and(|seen| lines.iter().all(|line| seen.contains_key(line)))
        })
    }

    /// The helper's output (qg_cov_contexts.py): {path: {"executed": [...], "contexts": {"<line>": [context, ...]}}}.
    /// A missing "contexts" is none; any other shape is an error, never an empty selection.
    pub fn from_json(value: &Value) -> Result<Contexts, String> {
        let files = value.as_object().ok_or("the contexts must be an object of files")?;
        let mut out = BTreeMap::new();
        for (path, entry) in files {
            let entry = entry.as_object().ok_or_else(|| format!("{path}: the entry must be an object"))?;
            let mut lines = BTreeMap::new();
            if let Some(contexts) = entry.get("contexts").filter(|v| !v.is_null()) {
                let map = contexts.as_object().ok_or_else(|| format!("{path}: contexts must be an object"))?;
                for (line, list) in map {
                    let number: usize = line.parse().map_err(|_| format!("{path}: line {line:?} is not a line number"))?;
                    let items = list
                        .as_array()
                        .ok_or_else(|| format!("{path}: line {line} has no context list"))?
                        .iter()
                        .map(|item| item.as_str().map(str::to_string))
                        .collect::<Option<Vec<String>>>()
                        .ok_or_else(|| format!("{path}: line {line} has a context that is not a string"))?;
                    lines.insert(number, items);
                }
            }
            out.insert(path.clone(), lines);
        }
        Ok(Contexts { files: out })
    }

    /// hasTestContexts: false when lines ran but none of them under a test context (pytest-cov before 7.1 records none).
    pub fn has_test_contexts(&self) -> bool {
        let lines: Vec<&Vec<String>> = self.files.values().flat_map(|lines| lines.values()).collect();
        lines.is_empty() || lines.iter().flat_map(|items| items.iter()).any(|context| !context.is_empty())
    }

    /// The tests that executed `file`'s `line` (repo-relative path). A line nothing executed touches no test.
    pub fn touched(&self, file: &str, line: usize) -> Touch {
        let contexts: &[String] = self.files.get(file).and_then(|lines| lines.get(&line)).map_or(&[], Vec::as_slice);
        Touch { nodes: node_ids(contexts), partial: contexts.iter().any(String::is_empty) }
    }
}

/// nodesOf: the node id of each test context ("<node id>|<phase>"); "" is left out. Sorted and unique.
pub fn node_ids(contexts: &[String]) -> Vec<String> {
    let mut ids: Vec<String> = contexts
        .iter()
        .filter(|context| !context.is_empty())
        .map(|context| context.rsplit_once('|').map_or(context.as_str(), |(id, _)| id).to_string())
        .collect();
    ids.sort();
    ids.dedup();
    ids
}

/// The tests one mutant run gets: the whole test command, the test ids that executed its line (`Selected`), or the
/// related test files of its source file (`Related`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Chosen {
    Whole,
    Selected(Vec<String>),
    Related(Vec<String>),
}

impl Chosen {
    /// The name the report gives the choice ("whole", "selected" or "related").
    pub fn name(&self) -> &'static str {
        match self {
            Chosen::Whole => "whole",
            Chosen::Selected(_) => "selected",
            Chosen::Related(_) => "related",
        }
    }
}

/// The choice for one mutant of `file` on the line `touch` describes: the tests that executed the line when there are
/// any, else its related test files, else the whole test command.
pub fn choose(touch: &Touch, file: &str, related: &Related, tree: &[String], text_of: &dyn Fn(&str) -> String) -> Chosen {
    if !touch.nodes.is_empty() {
        return Chosen::Selected(touch.nodes.clone());
    }
    related_choice(file, related, tree, text_of)
}

/// The related test files of `file` as a choice: Related with the files, or Whole when there are none.
pub fn related_choice(file: &str, related: &Related, tree: &[String], text_of: &dyn Fn(&str) -> String) -> Chosen {
    match related_test_files(file, related, tree, text_of) {
        files if files.is_empty() => Chosen::Whole,
        files => Chosen::Related(files),
    }
}

/// The repo-relative files under `root` (not through symlinks, not .git), sorted.
pub fn tree_files(root: &Path) -> Vec<String> {
    let mut out = Vec::new();
    walk(root, root, &mut out);
    out.sort();
    out
}

fn walk(root: &Path, dir: &Path, out: &mut Vec<String>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    let mut paths: Vec<PathBuf> = entries.filter_map(|entry| entry.ok().map(|entry| entry.path())).collect();
    paths.sort();
    for path in paths {
        let Ok(kind) = fs::symlink_metadata(&path).map(|meta| meta.file_type()) else {
            continue;
        };
        if kind.is_dir() {
            if path.file_name().is_some_and(|name| name != ".git") {
                walk(root, &path, out);
            }
        } else if kind.is_file() {
            if let Ok(relative) = path.strip_prefix(root) {
                out.push(relative.to_string_lossy().to_string());
            }
        }
    }
}

/// The text of a repo-relative file of `root` ("" when it can't be read).
pub fn read_text(root: &Path, relative: &str) -> String {
    fs::read_to_string(root.join(relative)).unwrap_or_default()
}
