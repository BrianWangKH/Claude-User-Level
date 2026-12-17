//! The change a branch makes, read from git: the diff base, the changed and untracked paths, the test patterns at the
//! base, and the repo-relative form of a path given on the command line. Mirrors scripts/branch_change.py (diffBase,
//! untracked, testPatterns, repoPath) and the flow mode and target branch of static-gate-core's gate/base.rs and
//! homeconfig.py, except the merge-in-progress base, which the session tool doesn't use.

use serde_json::Value;
use std::fs;
use std::path::{Component, Path, PathBuf};
use std::process::Command;

/// The hooks' state directory at a checkout's root: never a changed or untracked file of the change.
pub const HOOK_STATE: &str = ".hook-only";
/// The guard-paths file of a repo: its "tests" entries name the test paths.
pub const GUARD_PATHS_FILE: &str = ".claude/guard-paths.json";
const FLOW_RECORD: &str = ".hook-only/flow-mode";
const TARGET_RECORD: &str = ".hook-only/target-branch";
const FLOW_DEFAULT: &str = "origin";

/// The stdout of a git command in root, bytes kept as they are; Err with git's stderr when it fails.
pub fn git_bytes(root: &Path, args: &[&str]) -> Result<Vec<u8>, String> {
    let output = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(args)
        .output()
        .map_err(|error| format!("git failed to start: {error}"))?;
    if output.status.success() {
        Ok(output.stdout)
    } else {
        Err(format!("git {} failed: {}", args.join(" "), String::from_utf8_lossy(&output.stderr).trim()))
    }
}

/// The trimmed stdout of a git command in root.
pub fn git(root: &Path, args: &[&str]) -> Result<String, String> {
    git_bytes(root, args).map(|out| String::from_utf8_lossy(&out).trim().to_string())
}

/// The NUL-separated entries of a git command's output.
fn nul_separated(root: &Path, args: &[&str]) -> Result<Vec<String>, String> {
    let out = git_bytes(root, args)?;
    Ok(String::from_utf8_lossy(&out).split('\0').filter(|path| !path.is_empty()).map(str::to_string).collect())
}

/// The root of the checkout holding directory.
pub fn checkout_root(directory: &Path) -> Result<PathBuf, String> {
    git(directory, &["rev-parse", "--show-toplevel"])
        .map(PathBuf::from)
        .map_err(|_| format!("{}: not a git checkout", directory.display()))
}

fn real(path: &str) -> PathBuf {
    fs::canonicalize(path).unwrap_or_else(|_| PathBuf::from(path))
}

/// The linked worktree holding a checkout (None for the main checkout) and the main checkout.
struct Checkouts {
    topic: Option<PathBuf>,
    main: PathBuf,
}

fn checkouts(root: &Path) -> Option<Checkouts> {
    let out = git(
        root,
        &["rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
    )
    .ok()?;
    let lines: Vec<PathBuf> = out.lines().map(real).collect();
    let [top, git_dir, common] = lines.as_slice() else {
        return None;
    };
    let main = common.parent().unwrap_or(common).to_path_buf();
    let topic = (git_dir != common).then(|| top.clone());
    Some(Checkouts { topic, main })
}

fn read_mode(path: &Path) -> Result<Option<String>, String> {
    match fs::read_to_string(path) {
        Ok(text) => {
            let value = text.trim();
            if value == "origin" || value == "local" {
                Ok(Some(value.to_string()))
            } else {
                Err(format!("{}: invalid flow mode {value:?}", path.display()))
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(format!("{}: can't read mode ({error})", path.display())),
    }
}

/// The flow mode of the checkout holding root: the linked worktree's record, else the main checkout's, else origin.
pub fn flow_mode(root: &Path) -> Result<String, String> {
    let Some(found) = checkouts(root) else {
        return Ok(FLOW_DEFAULT.to_string());
    };
    for dir in found.topic.iter().chain(std::iter::once(&found.main)) {
        if let Some(mode) = read_mode(&dir.join(FLOW_RECORD))? {
            return Ok(mode);
        }
    }
    Ok(FLOW_DEFAULT.to_string())
}

fn ref_exists(root: &Path, reference: &str) -> bool {
    git(root, &["rev-parse", "-q", "--verify", reference]).is_ok()
}

/// The main checkout's current branch as a base ref: itself in local mode, origin/<branch> in origin mode, each only
/// when that ref exists.
fn main_branch(root: &Path, mode: &str) -> Option<String> {
    let branch = git(root, &["symbolic-ref", "--quiet", "--short", "HEAD"]).ok().filter(|b| !b.is_empty())?;
    if mode == "local" {
        ref_exists(root, &format!("refs/heads/{branch}")).then_some(branch)
    } else {
        ref_exists(root, &format!("refs/remotes/origin/{branch}")).then(|| format!("origin/{branch}"))
    }
}

/// The linked worktree's recorded target as a base ref; a missing record, an invalid name or a target the main checkout
/// doesn't have is an error (the gates fail closed the same way).
fn linked_target(topic: &Path, main: &Path, mode: &str) -> Result<String, String> {
    let file = topic.join(TARGET_RECORD);
    let text = fs::read_to_string(&file)
        .map_err(|error| format!("{}: target branch record is missing or unreadable ({error})", file.display()))?;
    let name = text.trim();
    let valid = !name.is_empty()
        && !name.contains('\0')
        && !name.starts_with('-')
        && git(main, &["check-ref-format", "--branch", name]).is_ok_and(|out| out == name);
    if !valid {
        return Err(format!("{}: invalid flow.target_branch name {name:?}", file.display()));
    }
    let reference = if mode == "local" { format!("refs/heads/{name}") } else { format!("refs/remotes/origin/{name}") };
    if !ref_exists(main, &reference) {
        return Err(format!("{}: recorded target {name:?} no longer exists ({reference})", file.display()));
    }
    Ok(if mode == "local" { name.to_string() } else { format!("origin/{name}") })
}

/// The branch the change is checked against as a base ref, None when there is none.
fn integration_branch(root: &Path, mode: &str) -> Result<Option<String>, String> {
    let Some(found) = checkouts(root) else {
        return Ok(None);
    };
    match found.topic {
        None => Ok(main_branch(root, mode)),
        Some(topic) => linked_target(&topic, &found.main, mode).map(Some),
    }
}

/// The diff base: the merge-base of HEAD with the integration branch. Err (the reason) when there is none.
pub fn diff_base(root: &Path) -> Result<String, String> {
    let mode = flow_mode(root)?;
    let Some(branch) = integration_branch(root, &mode)? else {
        return Err("no diff base: no target branch".to_string());
    };
    git(root, &["merge-base", "HEAD", branch.as_str()])
        .ok()
        .filter(|base| !base.is_empty())
        .ok_or_else(|| format!("no diff base: no merge-base with {branch}"))
}

/// The untracked files git doesn't ignore, the hooks' state aside.
pub fn untracked(root: &Path) -> Result<Vec<String>, String> {
    let listed = nul_separated(root, &["ls-files", "--others", "--exclude-standard", "-z"])?;
    let state = format!("{HOOK_STATE}/");
    Ok(listed.into_iter().filter(|path| path != HOOK_STATE && !path.starts_with(&state)).collect())
}

/// The tracked paths that differ between base and the working tree (a rename as its old and its new path). Every option
/// that decides what git lists is given, so the user's and the repo's diff settings change nothing.
fn differing_paths(root: &Path, base: &str) -> Result<Vec<String>, String> {
    nul_separated(
        root,
        &[
            "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--no-relative",
            "--ignore-submodules=none", base, "--",
        ],
    )
}

/// The repo-relative paths that differ between base and the working tree, sorted: added, changed and deleted files and
/// the untracked files.
pub fn changed_paths(root: &Path, base: &str) -> Result<Vec<String>, String> {
    let mut paths: Vec<String> = differing_paths(root, base)?.into_iter().chain(untracked(root)?).collect();
    paths.sort();
    paths.dedup();
    Ok(paths)
}

/// The tracked and untracked files of the checkout, repo-relative (every one, deleted ones included).
pub fn listed_files(root: &Path) -> Result<Vec<String>, String> {
    let mut paths = nul_separated(root, &["ls-files", "-z"])?;
    paths.extend(untracked(root)?);
    Ok(paths)
}

/// The "tests" entries of the guard-paths file as committed at base: None when the file isn't there, Err when it isn't a
/// JSON object with a list of path strings. A falsy "tests" value is an empty list (Python's `or []`).
pub fn test_patterns(root: &Path, base: &str) -> Result<Option<Vec<String>>, String> {
    let spec = format!("{base}:{GUARD_PATHS_FILE}");
    let Ok(shown) = git_bytes(root, &["show", spec.as_str()]) else {
        return Ok(None);
    };
    let value: Value = serde_json::from_str(&String::from_utf8_lossy(&shown))
        .map_err(|error| format!("{GUARD_PATHS_FILE} at {} can't be read: {error}", short(base)))?;
    let object = value
        .as_object()
        .ok_or_else(|| format!("{GUARD_PATHS_FILE} at {} can't be read: not a JSON object", short(base)))?;
    let tests = match object.get("tests") {
        None | Some(Value::Null) | Some(Value::Bool(false)) => return Ok(Some(Vec::new())),
        Some(Value::Number(number)) if number.as_f64() == Some(0.0) => return Ok(Some(Vec::new())),
        Some(Value::String(text)) if text.is_empty() => return Ok(Some(Vec::new())),
        Some(Value::Array(items)) if items.is_empty() => return Ok(Some(Vec::new())),
        Some(Value::Array(items)) => items,
        Some(_) => return Err(format!("{GUARD_PATHS_FILE} at {}: \"tests\" is not a list of paths", short(base))),
    };
    tests
        .iter()
        .map(|item| item.as_str().map(str::to_string))
        .collect::<Option<Vec<String>>>()
        .map(Some)
        .ok_or_else(|| format!("{GUARD_PATHS_FILE} at {}: \"tests\" is not a list of paths", short(base)))
}

/// The first twelve characters of a commit, as the messages show it.
pub fn short(base: &str) -> &str {
    base.get(..12).unwrap_or(base)
}

/// `path` with its `.` and `..` parts resolved lexically (Python's normpath).
fn normalize(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// A path given on the command line (absolute, or relative to directory) as a repo-relative path ("." for the root);
/// Err (a usage error) for one outside the repo.
pub fn repo_path(root: &Path, given: &str, directory: &Path) -> Result<String, String> {
    let root = normalize(&real(&root.to_string_lossy()));
    let directory = real(&directory.to_string_lossy());
    let joined = normalize(&directory.join(given));
    let relative = joined
        .strip_prefix(&root)
        .map_err(|_| format!("{given}: outside the repo {}", root.display()))?;
    let parts: Vec<String> = relative.components().map(|part| part.as_os_str().to_string_lossy().to_string()).collect();
    Ok(if parts.is_empty() { ".".to_string() } else { parts.join("/") })
}
