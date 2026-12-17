//! Input validation (plan Rule 9), run before any tool starts. Invalid input is an error report.

/// `<rev>..<rev>` exactly: each rev `[0-9A-Za-z._/-]+`, not starting with `-` or `.`, not ending with `.`, and
/// without `..` inside. So `a...b` (the symmetric form), `a..b..c` and empty sides are errors.
///
/// # Errors
///
/// Returns an error when `text` has no `..`, or when either side is not a plain revision as described above.
pub fn range(text: &str) -> Result<(), String> {
    let (from, to) = text
        .split_once("..")
        .ok_or_else(|| format!("range {text:?} is not <rev>..<rev>"))?;
    for rev in [from, to] {
        if !plain_rev(rev) {
            return Err(format!("range {text:?} has an invalid revision {rev:?}"));
        }
    }
    Ok(())
}

/// A name, version or path argument: not empty and not starting with `-` (so it can't be a flag).
///
/// # Errors
///
/// Returns an error naming `what` when `text` is empty or starts with `-`.
pub fn plain_arg(what: &str, text: &str) -> Result<(), String> {
    if text.is_empty() {
        return Err(format!("{what} is empty"));
    }
    if text.starts_with('-') {
        return Err(format!("{what} {text:?} starts with '-' and would read as an option"));
    }
    Ok(())
}

fn plain_rev(rev: &str) -> bool {
    !rev.is_empty()
        && !rev.starts_with('-')
        && !rev.starts_with('.')
        && !rev.ends_with('.')
        && !rev.contains("..")
        && rev
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '/' | '-'))
}
