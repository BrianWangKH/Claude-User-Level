//! The base of a change for a caller that judges findings itself (lint-gate's `ruff`): the checkout and the diff base the
//! own check resolves (`flow_mode`, `diff_base`), and for one file its version on that base and how its current lines map
//! onto it. Every git call reads git's own diff: no external diff program and no text conversion, as the driver's git
//! (`driver_git_options`), with literal pathspecs. Anything that can't be told is an error, never "nothing changed".

use super::{check_root, diff_base, flow_mode, git_bytes};
use regex::Regex;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

/// The checkout and the commit a change is judged against: the own check's diff base. `renames` maps a renamed file's
/// current path to its base path (`git diff -M`, the rename detection of the own check's changed lines).
#[derive(Clone, Debug)]
pub struct ChangeBase {
    pub root: PathBuf,
    pub base: String,
    renames: BTreeMap<String, String>,
}

/// One hunk of `git diff -U0`: `old_count` base lines from `old_start` became `new_count` lines from `new_start`. A count
/// of 0 puts its start on the line before the empty range, as git writes it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Hunk {
    pub old_start: u64,
    pub old_count: u64,
    pub new_start: u64,
    pub new_count: u64,
}

/// How the lines of a file's current version map onto its base version: a line inside a hunk is changed (added or
/// edited), every other line is the base line it was, shifted by the hunks above it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LineMap {
    hunks: Vec<Hunk>,
}

/// A file's version on the base.
#[derive(Clone, Debug)]
pub enum BaseFile {
    /// The base has no regular file at its path (an added or untracked file, or a symlink there): all of it is new.
    New,
    /// The base has it at `path` (the rename source of a renamed file) with `text`; `lines` maps the current lines.
    Old { path: String, text: String, lines: LineMap },
}

/// The hunk of one `@@ -a[,b] +c[,d] @@` header line: a count left out is 1.
fn hunk_of(header: &Regex, line: &str) -> std::result::Result<Hunk, String> {
    let parts = header.captures(line).ok_or_else(|| format!("unreadable hunk header {line:?}"))?;
    let read = |index: usize| {
        parts.get(index).map_or(Ok(1), |m| m.as_str().parse::<u64>()).map_err(|e| format!("hunk header {line:?}: {e}"))
    };
    Ok(Hunk { old_start: read(1)?, old_count: read(2)?, new_start: read(3)?, new_count: read(4)? })
}

impl LineMap {
    #[must_use]
    pub fn from_hunks(mut hunks: Vec<Hunk>) -> LineMap {
        hunks.sort_by_key(|hunk| hunk.new_start);
        LineMap { hunks }
    }

    /// The hunks of the `git diff -U0` output of one file.
    ///
    /// # Errors
    ///
    /// A hunk header that can't be read, or the output of more than one file.
    pub fn parse(diff: &str) -> std::result::Result<LineMap, String> {
        let header = Regex::new(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@").map_err(|e| e.to_string())?;
        let mut hunks = Vec::new();
        let mut files = 0;
        for line in diff.lines() {
            if line.starts_with("diff --git ") {
                files += 1;
            } else if line.starts_with("@@") {
                hunks.push(hunk_of(&header, line)?);
            }
        }
        if files > 1 {
            return Err(format!("the diff of one file has {files} file sections"));
        }
        Ok(LineMap::from_hunks(hunks))
    }

    /// Whether the current line is one the change added or edited.
    #[must_use]
    pub fn is_changed(&self, line: u64) -> bool {
        self.hunks
            .iter()
            .any(|hunk| hunk.new_count > 0 && (hunk.new_start..hunk.new_start + hunk.new_count).contains(&line))
    }

    /// The base line the current line was, or None for a changed line.
    #[must_use]
    pub fn base_line(&self, line: u64) -> Option<u64> {
        if self.is_changed(line) {
            return None;
        }
        let mut offset: i128 = 0;
        for hunk in &self.hunks {
            let after = |start: u64, count: u64| i128::from(if count > 0 { start + count } else { start + 1 });
            let new_next = after(hunk.new_start, hunk.new_count);
            if new_next > i128::from(line) {
                break;
            }
            offset = after(hunk.old_start, hunk.old_count) - new_next;
        }
        u64::try_from(i128::from(line) + offset).ok().filter(|base| *base > 0)
    }
}

/// The checkout holding `directory` and its diff base, as the own check finds them, with the renames of the change.
///
/// # Errors
///
/// The directory is no git checkout, the flow mode or target record is unusable, the change has no diff base (in either
/// flow mode: a caller that compares with the base can't do without one), or git fails.
pub fn change_base(directory: &Path) -> std::result::Result<ChangeBase, String> {
    let root = check_root(directory).map_err(|e| format!("{}: not a git checkout ({e})", directory.display()))?;
    let root = fs::canonicalize(&root).unwrap_or(root);
    let mode = flow_mode(&root).map_err(|e| e.to_string())?;
    let base = diff_base(&root, &mode).map_err(|e| e.to_string())?.ok_or_else(|| {
        format!("{}: no diff base in {mode} mode (no target branch or no merge-base to compare with)", root.display())
    })?;
    let renames = renames_of(&root, &base)?;
    Ok(ChangeBase { root, base, renames })
}

impl ChangeBase {
    /// The base version of the file at `path` (relative to the root), and its line map.
    ///
    /// # Errors
    ///
    /// The path is not a plain relative path inside the checkout, or git can't list, read or diff it.
    pub fn file(&self, path: &str) -> std::result::Result<BaseFile, String> {
        plain_relative(path)?;
        let base_path = self.renames.get(path).cloned().unwrap_or_else(|| path.to_owned());
        let Some(object) = self.blob(&base_path)? else {
            return Ok(BaseFile::New);
        };
        let text = git_bytes(&self.root, &["cat-file", "blob", &object]).map_err(|e| e.to_string())?;
        let text = String::from_utf8(text).map_err(|_| format!("{base_path} at the diff base is not UTF-8 text"))?;
        let mut args = vec![
            "--literal-pathspecs",
            "diff",
            "-U0",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--text",
            "-M",
            self.base.as_str(),
            "--",
            base_path.as_str(),
        ];
        if base_path != path {
            args.push(path);
        }
        let diff = git_bytes(&self.root, &args).map_err(|e| e.to_string())?;
        let lines = LineMap::parse(&String::from_utf8_lossy(&diff)).map_err(|e| format!("{path}: {e}"))?;
        Ok(BaseFile::Old { path: base_path, text, lines })
    }

    /// The object id of the regular file at `path` on the base, or None when the base has none there.
    fn blob(&self, path: &str) -> std::result::Result<Option<String>, String> {
        let listing = git_bytes(&self.root, &["--literal-pathspecs", "ls-tree", "-z", "--full-tree", self.base.as_str(), "--", path])
            .map_err(|e| e.to_string())?;
        for entry in listing.split(|b| *b == 0).filter(|entry| !entry.is_empty()) {
            let entry = String::from_utf8_lossy(entry);
            let Some((meta, name)) = entry.split_once('\t') else {
                return Err(format!("unreadable ls-tree entry {entry:?}"));
            };
            let fields: Vec<&str> = meta.split(' ').collect();
            if name == path {
                return Ok(match fields.as_slice() {
                    ["100644" | "100755", "blob", object] => Some((*object).to_owned()),
                    _ => None,
                });
            }
        }
        Ok(None)
    }
}

/// A path relative to the root that stays inside it: no empty, absolute, `.` or `..` component.
fn plain_relative(path: &str) -> std::result::Result<(), String> {
    let plain = !path.is_empty() && !path.starts_with('/') && path.split('/').all(|part| !matches!(part, "" | "." | ".."));
    if plain {
        Ok(())
    } else {
        Err(format!("{path:?} is not a path inside the checkout"))
    }
}

/// The renames of the change: current path to base path (`git diff -M --name-status -z`).
fn renames_of(root: &Path, base: &str) -> std::result::Result<BTreeMap<String, String>, String> {
    let listing = git_bytes(
        root,
        &["diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", "--name-status", "-z", "--diff-filter=R", base, "--"],
    )
    .map_err(|e| e.to_string())?;
    let fields: Vec<String> =
        listing.split(|b| *b == 0).filter(|f| !f.is_empty()).map(|f| String::from_utf8_lossy(f).into_owned()).collect();
    let mut renames = BTreeMap::new();
    for entry in fields.chunks(3) {
        match entry {
            [status, old, new] if status.starts_with('R') => {
                renames.insert(new.clone(), old.clone());
            }
            _ => return Err(format!("unreadable rename entry {entry:?}")),
        }
    }
    Ok(renames)
}

#[cfg(test)]
#[path = "baseline_tests.rs"]
mod tests;
