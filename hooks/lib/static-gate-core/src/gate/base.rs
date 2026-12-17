//! The diff base: flow mode, the checked branch and the merge-base. Mirrors homeconfig.py (_checkouts, flowMode,
//! integrationBranch, _targetName) and qg_common.py (diffBase, defaultBase, mergingBase); the Python gate is the oracle.

use super::*;

const FLOW_DEFAULT: &str = "origin";
const FLOW_RECORD: &str = ".hook-only/flow-mode";
const TARGET_RECORD: &str = ".hook-only/target-branch";

/// The commit the change is checked against, or None when nothing is to be checked (origin mode without a branch or
/// merge-base). Local mode without one is a config error (qg_common.diffBase).
pub(crate) fn diff_base(root: &Path, mode: &str) -> Result<Option<String>> {
    let Some(branch) = integration_branch(root, mode)? else {
        return no_base(mode, "no target branch to diff against (in origin mode the current branch needs an origin copy)");
    };
    match merging_base(root, &branch).or_else(|| git(root, &["merge-base", "HEAD", &branch]).ok()) {
        Some(base) => Ok(Some(base)),
        None => no_base(mode, &format!("no merge-base of HEAD with {branch}")),
    }
}

/// The flow mode of the checkout holding root: the linked worktree's record, else the main checkout's, else origin
/// (homeconfig.flowMode).
pub(crate) fn flow_mode(root: &Path) -> Result<String> {
    let Some((topic, main)) = checkouts(root) else {
        return Ok(FLOW_DEFAULT.to_owned());
    };
    for dir in topic.into_iter().chain(Some(main)) {
        if let Some(mode) = read_mode(&dir.join(FLOW_RECORD))? {
            return Ok(mode);
        }
    }
    Ok(FLOW_DEFAULT.to_owned())
}

/// The branch the change is checked against, as a base ref: the main checkout's current branch, or a linked worktree's
/// recorded target (homeconfig.integrationBranch).
pub(crate) fn integration_branch(root: &Path, mode: &str) -> Result<Option<String>> {
    if mode != "origin" && mode != "local" {
        return Err(Error::Config(format!(
            "flow mode {mode:?} is not one of origin, local"
        )));
    }
    let Some((topic, main)) = checkouts(root) else {
        return Ok(None);
    };
    match topic {
        None => Ok(main_branch(root, mode)),
        Some(topic) => linked_target(&topic, &main, mode).map(Some),
    }
}

/// (the linked worktree holding root or None, the main checkout), None outside git (homeconfig._checkouts).
fn checkouts(root: &Path) -> Option<(Option<PathBuf>, PathBuf)> {
    let out = git(
        root,
        &[
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--absolute-git-dir",
            "--git-common-dir",
        ],
    )
    .ok()?;
    let lines: Vec<PathBuf> = out.lines().map(real_path).collect();
    let [top, git_dir, common] = lines.as_slice() else {
        return None;
    };
    let main = common.parent().unwrap_or(common.as_path()).to_path_buf();
    let topic = (git_dir != common).then(|| top.clone());
    Some((topic, main))
}

fn real_path(line: &str) -> PathBuf {
    fs::canonicalize(line).unwrap_or_else(|_| PathBuf::from(line))
}

/// The main checkout's current branch: itself in local mode, origin/<branch> in origin mode, each only when it exists.
fn main_branch(root: &Path, mode: &str) -> Option<String> {
    let branch = git(root, &["symbolic-ref", "--quiet", "--short", "HEAD"])
        .ok()
        .filter(|b| !b.is_empty())?;
    if mode == "local" {
        ref_exists(root, &format!("refs/heads/{branch}")).then_some(branch)
    } else {
        ref_exists(root, &format!("refs/remotes/origin/{branch}"))
            .then(|| format!("origin/{branch}"))
    }
}

/// The linked worktree's recorded target as a base ref. A missing or unreadable record, an invalid name, or a target
/// the main checkout doesn't have is a config error: the gate fails closed (homeconfig.integrationBranch).
fn linked_target(topic: &Path, main: &Path, mode: &str) -> Result<String> {
    let file = topic.join(TARGET_RECORD);
    let text = fs::read_to_string(&file).map_err(|e| {
        Error::Config(format!(
            "{}: target branch record is missing or unreadable ({e})",
            file.display()
        ))
    })?;
    let name = text.trim();
    if !valid_target_name(main, name) {
        return Err(Error::Config(format!(
            "{}: invalid flow.target_branch name {name:?}",
            file.display()
        )));
    }
    let reference = if mode == "local" {
        format!("refs/heads/{name}")
    } else {
        format!("refs/remotes/origin/{name}")
    };
    if !ref_exists(main, &reference) {
        return Err(Error::Config(format!(
            "{}: recorded target {name:?} no longer exists ({reference})",
            file.display()
        )));
    }
    Ok(if mode == "local" {
        name.to_owned()
    } else {
        format!("origin/{name}")
    })
}

fn valid_target_name(main: &Path, name: &str) -> bool {
    !name.is_empty()
        && !name.contains('\0')
        && !name.starts_with('-')
        && git(main, &["check-ref-format", "--branch", name]).is_ok_and(|out| out == name)
}

fn ref_exists(root: &Path, reference: &str) -> bool {
    git(root, &["rev-parse", "-q", "--verify", reference]).is_ok()
}

/// The base of the merge commit in progress (its MERGE_HEAD with the branch), or None when the merge gives none
/// (qg_common.mergingBase).
fn merging_base(root: &Path, branch: &str) -> Option<String> {
    let merged = git(
        root,
        &["rev-parse", "-q", "--verify", "MERGE_HEAD^{commit}"],
    )
    .ok()
    .filter(|s| !s.is_empty())?;
    let base = git(root, &["merge-base", branch, "HEAD", merged.as_str()]).ok()?;
    git(root, &["merge-base", base.as_str(), "HEAD"]).ok()?;
    Some(base)
}

fn no_base(mode: &str, why: &str) -> Result<Option<String>> {
    if mode == "local" {
        Err(Error::Config(format!(
            "local mode, but no diff base: {why}"
        )))
    } else {
        Ok(None)
    }
}

fn read_mode(path: &Path) -> Result<Option<String>> {
    match fs::read_to_string(path) {
        Ok(s) => {
            let value = s.trim();
            if value == "origin" || value == "local" {
                Ok(Some(value.into()))
            } else {
                Err(Error::Config(format!(
                    "{}: invalid flow mode {value:?}",
                    path.display()
                )))
            }
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(Error::Config(format!(
            "{}: can't read mode ({e})",
            path.display()
        ))),
    }
}

#[cfg(test)]
#[path = "base_tests.rs"]
mod tests;
