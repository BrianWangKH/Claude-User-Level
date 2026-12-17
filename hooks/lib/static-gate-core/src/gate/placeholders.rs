//! Placeholders in command strings and where they may appear.

use super::*;

pub(crate) fn collect_strings(value: &Value, where_: &str, out: &mut Vec<(String, String)>) {
    match value {
        Value::String(text) => out.push((where_.to_owned(), text.clone())),
        Value::Array(values) => {
            for (i, value) in values.iter().enumerate() {
                collect_strings(value, &format!("{where_}[{i}]"), out);
            }
        }
        Value::Object(values) => {
            for (key, value) in values {
                collect_strings(value, &format!("{where_}.{key}"), out);
            }
        }
        _ => {}
    }
}

pub(crate) fn placeholders(text: &str) -> Vec<String> {
    let bytes = text.as_bytes();
    let mut out = Vec::new();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'{' || (i > 0 && bytes[i - 1] == b'{') {
            i += 1;
            continue;
        }
        let Some(relative) = text[i + 1..].find('}') else {
            i += 1;
            continue;
        };
        let end = i + 1 + relative;
        if end + 1 < bytes.len() && bytes[end + 1] == b'}' {
            i = end + 2;
            continue;
        }
        let name = &text[i + 1..end];
        if !name.is_empty() && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
            out.push(name.to_owned());
        }
        i = end + 1;
    }
    out
}

pub(crate) fn runtime_placeholder(where_: &str, name: &str) -> bool {
    let mut allowed = vec!["repo", "root"];
    if where_.contains(".coverage") {
        allowed.extend(["report", "report_dir", "workers", "changed_dirs"]);
    } else if where_.contains(".test")
        || where_.contains(".suite")
        || where_.contains(".select.pytest")
    {
        allowed.push("workers");
    } else if where_.contains(".go_bin") || where_.contains(".env") {
        allowed.extend(["report", "report_dir"]);
    } else if where_.contains(".select.fallback") {
        allowed.push("component");
    }
    allowed.contains(&name)
}
