//! Profile-driven changed-line unused-import rule. Ported from the retired static gate's imports rule; the lint gate's
//! own check runs it for a language whose profile lists `unused_import` in `own_rules`.

use crate::{complexity, static_rules::Finding};
use regex::Regex;
use serde_json::Value;
use std::collections::BTreeSet;

fn regex(pattern: &str) -> Result<Regex, String> {
    Regex::new(pattern).map_err(|e| e.to_string())
}
fn stmt_end(lines: &[&str], first: usize) -> usize {
    let mut depth = 0i32;
    let mut last = first;
    while last < lines.len() {
        for c in lines[last].chars() {
            if matches!(c, '(' | '[' | '{') {
                depth += 1;
            } else if ")]}".contains(c) {
                depth -= 1;
            }
        }
        if (depth <= 0 && !lines[last].trim_end().ends_with('\\')) || last + 1 >= lines.len() {
            break;
        }
        last += 1;
    }
    last
}
fn clauses(profile: &Value) -> Vec<&Value> {
    match profile.get("import_names") {
        Some(Value::Array(a)) => a.iter().collect(),
        Some(Value::Object(_)) => vec![&profile["import_names"]],
        _ => Vec::new(),
    }
}
fn imported(
    lines: &[&str],
    first: usize,
    last: usize,
    profile: &Value,
) -> Result<Vec<(String, usize)>, String> {
    let parts: Vec<String> = (first..=last)
        .map(|i| lines[i].trim().trim_end_matches('\\').trim_end().to_owned())
        .collect();
    let joined = parts.join(" ");
    for clause in clauses(profile) {
        let cp = clause
            .get("clause")
            .and_then(Value::as_str)
            .ok_or("missing import clause pattern")?;
        let ip = clause
            .get("item")
            .and_then(Value::as_str)
            .ok_or("missing import item pattern")?;
        let c = regex(cp)?;
        let Some(caps) = c.captures(&joined) else {
            continue;
        };
        let group = caps.get(1).ok_or("import clause has no capture group")?;
        let item = regex(ip)?;
        let mut out = Vec::new();
        let mut cursor = group.start();
        for part in group.as_str().split(',') {
            let trimmed = part.trim();
            let left = part.len() - part.trim_start().len();
            if let Some(capture) = item.captures(trimmed) {
                if let Some(m) = capture.get(1) {
                    let rel = cursor + left + m.start();
                    let line = line_for_offset(&parts, first, rel);
                    out.push((m.as_str().to_owned(), line));
                }
            }
            cursor += part.len() + 1;
        }
        return Ok(out);
    }
    Ok(Vec::new())
}
fn line_for_offset(lines: &[String], first: usize, offset: usize) -> usize {
    let mut n = 0;
    for (i, line) in lines.iter().enumerate() {
        if offset < n + line.len() {
            return first + i + 1;
        }
        n += line.len() + 1;
    }
    first + lines.len()
}
fn is_exempt(raw: &[&str], first: usize, last: usize, profile: &Value) -> bool {
    let chunk = raw[first..=last].join("\n");
    let lang = profile.get("body").and_then(Value::as_str);
    // The Python and TS patterns contain a negative lookahead; evaluate it as a
    // predicate because Rust's regex crate intentionally has no lookaround support.
    if let Some(comment) = profile.get("line_comment").and_then(Value::as_str) {
        // qg_imports.isExempt matches the "\n"-joined raw lines; a line here is what lies between two "\n".
        let has_noqa = chunk.split('\n').any(|line| {
            comment_body(line, comment, profile).is_some_and(|body| {
                let Some(tail) = body.trim_start().strip_prefix("noqa") else {
                    return false;
                };
                !tail.trim_start().starts_with(':')
                    || tail
                        .trim_start()
                        .strip_prefix(':')
                        .is_some_and(|rest| Regex::new(r"\bF401\b").unwrap().is_match(rest))
            })
        });
        if has_noqa
            || (lang == Some("indent") && chunk.trim_start().starts_with("from __future__ import"))
        {
            return true;
        }
    }
    if let Some(p) = profile.get("import_exempt").and_then(Value::as_str) {
        if let Ok(r) = regex(p) {
            if r.is_match(&chunk) {
                return true;
            }
        }
    }
    false
}
fn comment_body<'a>(line: &'a str, comment: &str, profile: &Value) -> Option<&'a str> {
    let quotes: Vec<&str> = profile
        .get("strings")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .collect();
    let escape = profile
        .get("escape")
        .and_then(Value::as_str)
        .and_then(|s| s.chars().next())
        .unwrap_or('\\');
    let mut quote: Option<&str> = None;
    let mut escaped = false;
    let mut i = 0;
    while i < line.len() {
        let tail = &line[i..];
        if let Some(q) = quote {
            if !escaped && tail.starts_with(q) {
                quote = None;
                i += q.len();
                continue;
            }
            let c = tail.chars().next().unwrap();
            escaped = !escaped && c == escape;
            i += c.len_utf8();
            continue;
        }
        if let Some(body) = tail.strip_prefix(comment) {
            return Some(body);
        }
        if let Some(q) = quotes
            .iter()
            .copied()
            .filter(|q| tail.starts_with(q))
            .max_by_key(|q| q.len())
        {
            quote = Some(q);
            i += q.len();
            continue;
        }
        i += tail.chars().next().unwrap().len_utf8();
    }
    None
}
fn used_names(
    text: &str,
    masked: &str,
    statements: &[(usize, usize)],
    profile: &Value,
) -> BTreeSet<String> {
    let mut lines: Vec<String> = masked.split('\n').map(str::to_owned).collect();
    for (a, b) in statements {
        for i in *a..=*b {
            if let Some(l) = lines.get_mut(i) {
                l.clear();
            }
        }
    }
    let mut body = lines.join("\n");
    if let (spans, Some(field_pattern)) = (
        complexity::string_spans(text, profile),
        profile.get("string_fields").and_then(Value::as_str),
    ) {
        if let Ok(field) = regex(field_pattern) {
            for (start, end) in spans {
                if start > end || end > text.len() {
                    continue;
                }
                let content = &text[start..end];
                if !interpolates(text, start, profile) {
                    continue;
                }
                for cap in field.captures_iter(content) {
                    if let Some(s) = cap.get(1) {
                        body.push(' ');
                        body.push_str(s.as_str());
                    }
                }
            }
        }
    }
    let mut names = BTreeSet::new();
    if let Ok(re) = Regex::new(r"(?:^|[^\w.])([\w]+)") {
        for c in re.captures_iter(&body) {
            if let Some(m) = c.get(1) {
                names.insert(m.as_str().to_owned());
            }
        }
    }
    if let Some(p) = profile.get("export_list").and_then(Value::as_str) {
        if let Ok(re) = regex(p) {
            let word = Regex::new(r"\w+").expect("constant word regex");
            for c in re.captures_iter(text) {
                if let Some(m) = c.get(1) {
                    names.extend(word.find_iter(m.as_str()).map(|x| x.as_str().to_owned()));
                }
            }
        }
    }
    names
}
fn interpolates(text: &str, start: usize, profile: &Value) -> bool {
    let Some(rule) = profile.get("interpolation") else {
        return false;
    };
    if let Some(quotes) = rule.get("quotes").and_then(Value::as_array) {
        let q = quotes
            .iter()
            .filter_map(Value::as_str)
            .find(|q| text[..start].ends_with(q));
        if q.is_none() {
            return false;
        }
    }
    if let Some(prefix) = rule.get("prefix").and_then(Value::as_str) {
        let before = &text[..start];
        let suffix = before
            .chars()
            .rev()
            .take(2)
            .collect::<String>()
            .chars()
            .rev()
            .collect::<String>();
        return Regex::new(prefix).is_ok_and(|r| r.is_match(&suffix));
    }
    true
}

/// The unused-import findings of one file, for the changed lines only.
///
/// # Errors
///
/// The profile's import patterns cannot be read or applied (the caller reports it as a measure error).
pub fn file_findings(
    path: &str,
    text: &str,
    changed: &BTreeSet<usize>,
    profile: &Value,
) -> Result<Vec<Finding>, String> {
    let masked = complexity::mask(text, profile);
    let lines: Vec<&str> = masked.split('\n').collect();
    let raw: Vec<&str> = text.split('\n').collect();
    let start = regex(
        profile
            .get("import_line")
            .and_then(Value::as_str)
            .ok_or("missing import_line")?,
    )?;
    let mut statements = Vec::new();
    let mut i = 0;
    while i < lines.len() {
        if start.is_match(lines[i]) {
            let end = stmt_end(&lines, i);
            statements.push((i, end));
            i = end + 1;
        } else {
            i += 1;
        }
    }
    let used = used_names(text, &masked, &statements, profile);
    let mut out = Vec::new();
    for (a, b) in statements {
        if is_exempt(&raw, a, b, profile) {
            continue;
        }
        for (name, line) in imported(&lines, a, b, profile)? {
            if changed.contains(&line) && !used.contains(&name) {
                let mut msg = format!("{path}:{line}: import {name} is never used — remove it");
                if let Some(comment) = profile.get("line_comment").and_then(Value::as_str) {
                    msg.push_str(", or mark a side-effect import with \"");
                    msg.push_str(comment);
                    msg.push_str(" noqa: F401\"");
                }
                out.push(Finding::in_file("unused_import", path, Some(line), msg));
            }
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn profile() -> Value {
        let all: Value = serde_json::from_str(include_str!("../../qg_langs.json")).unwrap();
        all["python"].clone()
    }
    #[test]
    fn multiline_import_names_map_to_physical_lines() {
        let p = profile();
        let text = "from pkg import (\n    unused,\n    used as alias,\n)\nprint(alias)\n";
        let found = file_findings("x.py", text, &[2, 3].into_iter().collect(), &p).unwrap();
        assert_eq!(found.len(), 1);
        assert!(found[0].text.contains("x.py:2: import unused"));
    }
    #[test]
    fn python_noqa_and_future_imports_are_exempt() {
        let p = profile();
        let text = "import os  # noqa: F401\nfrom __future__ import annotations\n";
        assert_eq!(
            file_findings("x.py", text, &[1, 2].into_iter().collect(), &p)
                .unwrap()
                .len(),
            0
        );
    }
    #[test]
    fn replacement_fields_count_as_uses() {
        let p = profile();
        let text = "from pkg import thing\nprint(f'{thing}')\n";
        assert_eq!(
            file_findings("x.py", text, &[1].into_iter().collect(), &p)
                .unwrap()
                .len(),
            0
        );
    }
}
