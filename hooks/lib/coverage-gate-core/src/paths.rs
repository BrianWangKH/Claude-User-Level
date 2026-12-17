//! Lexical path helpers for a coverage run (Python: os.path.join, normpath, relpath, dirname as qg_common uses them). The
//! parsers' own path arithmetic is crap-gate-core's text module, reused here, never copied.

use crate::text::{join, normpath, relpath};
use std::collections::BTreeSet;
use std::env;
use std::path::Path;

/// The absolute, lexically normalized form of `path` (relative paths are taken from the working directory).
pub fn absolute(path: &Path) -> Result<String, String> {
    let full = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir()
            .map_err(|e| format!("the working directory can't be read ({e})"))?
            .join(path)
    };
    let text = full
        .to_str()
        .ok_or_else(|| format!("{} is not valid UTF-8", full.display()))?;
    Ok(normpath(text))
}

/// `base` joined with `rel` and normalized (os.path.join, then normpath).
pub fn join_absolute(base: &str, rel: &str) -> String {
    normpath(&join(base, rel))
}

/// qg_common.changedDirs: the sorted directories of `files` (repo-relative, under `root`), relative to `cwd`; ["."] when
/// there are none, so a run never measures nothing. Both `root` and `cwd` are absolute.
pub fn changed_dirs(root: &str, cwd: &str, files: &[String]) -> Result<Vec<String>, String> {
    let mut dirs = BTreeSet::new();
    for file in files {
        let dir = join(root, dirname(file));
        dirs.insert(relpath(&dir, cwd).map_err(|e| e.to_string())?);
    }
    if dirs.is_empty() {
        dirs.insert(".".to_string());
    }
    Ok(dirs.into_iter().collect())
}

/// posixpath.dirname: the part before the last slash ("" when there is none).
fn dirname(path: &str) -> &str {
    match path.rfind('/') {
        Some(0) => "/",
        Some(at) => &path[..at],
        None => "",
    }
}
