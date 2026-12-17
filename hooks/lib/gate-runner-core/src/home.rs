//! The Claude home a gate runs from, and the path settings that point at files shipped inside it.
//!
//! A path setting whose target ships in the home takes either an absolute path (a machine's override, set in
//! config/local.json) or a path relative to the home root (the tracked default in config/home.json), so one default
//! resolves on every machine. Tool binaries and offline stores are installed per machine and stay absolute.

use std::env;
use std::path::{Component, Path, PathBuf};

/// The home's config file, relative to the home root.
pub const HOME_CONFIG: &str = "config/home.json";

/// The Claude home root: the home of the installed gate executable when it has the installed layout and holds
/// config/home.json, else the source tree of the gate crate (`manifest_dir` is its `CARGO_MANIFEST_DIR`,
/// `<root>/hooks/gates/<gate>`, whose home is `<root>`). The installed layout is `<home>/hooks/bin/<gate>`.
///
/// # Errors
///
/// Returns the error of [`home_root_for`] for the running executable.
pub fn home_root(gate: &str, manifest_dir: &str) -> Result<PathBuf, String> {
    // nosemgrep: current-exe — used only to locate installed resources; layout and config are checked below.
    home_root_for(env::current_exe().ok().as_deref(), gate, manifest_dir)
}

/// `home_root` for a given executable path (None when it is unknown). An executable in the installed layout is
/// never resolved to the source tree: its home must hold config/home.json, else that is the error.
///
/// # Errors
///
/// Returns an error when the executable is in the installed layout but its home has no config/home.json, or when
/// the source-tree fallback (`manifest_dir/../../..`) can't be resolved or has no config/home.json.
pub fn home_root_for(exe: Option<&Path>, gate: &str, manifest_dir: &str) -> Result<PathBuf, String> {
    if let Some(home) = exe.and_then(|exe| installed_home(exe, gate)) {
        return if home.join(HOME_CONFIG).is_file() {
            Ok(home)
        } else {
            Err(format!("{gate} is installed under {} but that home has no {HOME_CONFIG}", home.display()))
        };
    }
    Path::new(manifest_dir)
        .join("../../..")
        .canonicalize()
        .ok()
        .filter(|p| p.join(HOME_CONFIG).is_file())
        .ok_or_else(|| "can't locate the Claude home config".to_string())
}

/// The home an executable of gate `gate` was installed under, from its path alone (no check of the files).
fn installed_home(exe: &Path, gate: &str) -> Option<PathBuf> {
    let named = |path: Option<&Path>, want: &str| path.and_then(Path::file_name).is_some_and(|s| s == want);
    if !named(Some(exe), gate) {
        return None;
    }
    let bin = exe.parent()?;
    if !named(Some(bin), "bin") {
        return None;
    }
    let hooks = bin.parent()?;
    if !named(Some(hooks), "hooks") {
        return None;
    }
    hooks.parent().map(Path::to_path_buf)
}

/// Resolves a path setting without touching the filesystem: an absolute path as it is, a relative one against `home`.
/// Empty and any `..` component are errors (a home path stays inside the home). `what` names the setting in errors.
///
/// # Errors
///
/// Returns an error naming `what` when `raw` is empty or has a `..` component.
pub fn resolve(home: &Path, raw: &str, what: &str) -> Result<PathBuf, String> {
    if raw.is_empty() {
        return Err(format!(
            "{what} is empty: set a home-relative path in config/home.json or an absolute path in config/local.json"
        ));
    }
    let path = Path::new(raw);
    if path.components().any(|c| c == Component::ParentDir) {
        return Err(format!("{what} {raw} has a .. component; a path must not leave the home"));
    }
    Ok(if path.is_absolute() { path.to_path_buf() } else { home.join(path) })
}

/// `resolve`, and the resolved path must be a regular file (fail closed: a missing file is an error).
///
/// # Errors
///
/// Returns the error of [`resolve`], or an error naming `what` when the resolved path is not a regular file.
pub fn file(home: &Path, raw: &str, what: &str) -> Result<PathBuf, String> {
    let path = resolve(home, raw, what)?;
    if !path.is_file() {
        return Err(format!("{what} {raw} is not a file (resolved to {})", path.display()));
    }
    Ok(path)
}
