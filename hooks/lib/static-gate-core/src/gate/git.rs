//! Git access and the tree fingerprint.

use super::*;

pub(crate) fn check_root(directory: &Path) -> Result<PathBuf> {
    git(directory, &["rev-parse", "--show-toplevel"]).map(PathBuf::from)
}

pub(crate) fn git(root: &Path, args: &[&str]) -> Result<String> {
    let mut command = Command::new("git");
    command.arg("-C").arg(root).args(args);
    let output = command
        .output()
        .map_err(|e| Error::Message(format!("git {} failed to start: {e}", args.join(" "))))?;
    if !output.status.success() {
        return Err(Error::Message(format!(
            "git {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&output.stderr).trim()
        )));
    }
    Ok(String::from_utf8_lossy(&output.stdout).trim().to_owned())
}

pub(crate) fn git_bytes(root: &Path, args: &[&str]) -> Result<Vec<u8>> {
    let output = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(args)
        .output()
        .map_err(|e| Error::Message(format!("git failed to start: {e}")))?;
    if !output.status.success() {
        return Err(Error::Message(format!(
            "git {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&output.stderr).trim()
        )));
    }
    Ok(output.stdout)
}

pub(crate) fn git_show(root: &Path, base: &str, path: &str) -> Result<Option<String>> {
    let spec = format!("{base}:{path}");
    let out = Command::new("git")
        .arg("-C")
        .arg(root)
        .args(["show", &spec])
        .output()
        .map_err(|e| Error::Message(e.to_string()))?;
    Ok(out
        .status
        .success()
        .then(|| String::from_utf8_lossy(&out.stdout).into_owned()))
}

pub(crate) fn git_show_json(root: &Path, base: &str, path: &str) -> Result<Option<Value>> {
    let Some(text) = git_show(root, base, path)? else {
        return Ok(None);
    };
    serde_json::from_str(&text)
        .map(Some)
        .map_err(|e| Error::Message(format!("JSONDecodeError: {path} at diff base: {e}")))
}
