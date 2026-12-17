//! The scratch copy of the checkout a slot runs its mutants in. Every file and directory is
//! copied, symlinks as links; the hooks' own state (`.hook-only` at the top) is left out, as Python does.

use std::fs;
use std::os::unix::fs::symlink;
use std::path::Path;

/// The hooks' state directory at the top of a checkout: never test input.
const HOOK_STATE: &str = ".hook-only";

/// Copies the checkout `from` into `to` (created; it must not exist yet).
pub fn copy_checkout(from: &Path, to: &Path) -> Result<(), String> {
    fs::create_dir(to).map_err(|e| format!("{} can't be created ({e})", to.display()))?;
    copy_dir(from, to, true)
}

fn copy_dir(from: &Path, to: &Path, top: bool) -> Result<(), String> {
    let entries = fs::read_dir(from).map_err(|e| format!("{}: can't be read ({e})", from.display()))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("{}: can't be read ({e})", from.display()))?;
        let name = entry.file_name();
        if top && name == HOOK_STATE {
            continue;
        }
        let source = entry.path();
        let target = to.join(&name);
        let kind = fs::symlink_metadata(&source)
            .map_err(|e| format!("{}: can't be read ({e})", source.display()))?
            .file_type();
        if kind.is_symlink() {
            let link = fs::read_link(&source).map_err(|e| format!("{}: can't be read ({e})", source.display()))?;
            symlink(link, &target).map_err(|e| format!("{} can't be linked ({e})", target.display()))?;
        } else if kind.is_dir() {
            fs::create_dir(&target).map_err(|e| format!("{} can't be created ({e})", target.display()))?;
            copy_dir(&source, &target, false)?;
        } else {
            fs::copy(&source, &target).map_err(|e| format!("{} can't be copied ({e})", source.display()))?;
        }
    }
    Ok(())
}
