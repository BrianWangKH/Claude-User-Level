//! Finding the programs a command names.

use super::*;

pub(crate) fn tool_available(program: &str) -> std::result::Result<PathBuf, ()> {
    if program.starts_with('~') || Path::new(program).is_absolute() {
        let path = if let Some(rest) = program.strip_prefix("~/") {
            env::var_os("HOME")
                .map(PathBuf::from)
                .unwrap_or_default()
                .join(rest)
        } else {
            PathBuf::from(program)
        };
        return executable_file(&path).then_some(path).ok_or(());
    }
    if program.contains('/') {
        return Err(());
    }
    for dir in env::split_paths(&env::var_os("PATH").unwrap_or_default()) {
        let candidate = dir.join(program);
        if executable_file(&candidate) {
            return Ok(candidate);
        }
    }
    Err(())
}

pub(crate) fn executable_file(path: &Path) -> bool {
    fs::metadata(path)
        .is_ok_and(|metadata| metadata.is_file() && metadata.permissions().mode() & 0o111 != 0)
}
