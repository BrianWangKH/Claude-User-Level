//! Language and path matching for changed files.

use super::*;

pub(crate) fn language_for<'a>(path: &str, langs: &'a Value) -> Option<&'a str> {
    let ext = Path::new(path).extension()?.to_str()?;
    langs.as_object()?.iter().find_map(|(name, profile)| {
        profile
            .get("extensions")?
            .as_array()?
            .iter()
            .any(|v| v.as_str().is_some_and(|s| s.trim_start_matches('.') == ext))
            .then_some(name.as_str())
    })
}

pub(crate) fn is_excluded(path: &str, patterns: &[Value]) -> bool {
    patterns
        .iter()
        .filter_map(Value::as_str)
        .any(|pattern| path_match(path, pattern))
}

pub(crate) fn path_match(path: &str, pattern: &str) -> bool {
    if !pattern.contains('*') && !pattern.contains('?') {
        return if pattern.ends_with('/') {
            path.starts_with(pattern)
        } else {
            path == pattern || path.starts_with(&format!("{pattern}/"))
        };
    }
    let mut out = String::new();
    let mut chars = pattern.char_indices().peekable();
    while let Some((index, ch)) = chars.next() {
        match ch {
            '*' if pattern[index..].starts_with("**/") => {
                out.push_str("(?:.*/)?");
                chars.next();
                chars.next();
            }
            '*' if pattern[index..].starts_with("**") => {
                out.push_str(".*");
                chars.next();
            }
            '*' => out.push_str("[^/]*"),
            '?' => out.push_str("[^/]"),
            _ => out.push_str(&regex::escape(&ch.to_string())),
        }
    }
    if !pattern.ends_with('/') {
        out.push_str(r"\z");
    }
    Regex::new(&out).map(|r| r.is_match(path)).unwrap_or(false)
}
