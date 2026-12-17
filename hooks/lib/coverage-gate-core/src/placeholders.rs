//! The `{name}` fields of a coverage command (Python: qg_common.expand, expandCoverage, commandEnv). `{{` and `}}` are
//! literal braces, as in str.format. A field no run fills is an error, never an empty string. `{changed_dirs}` makes one
//! argv item per directory; the other runtime fields fill once.

use std::collections::BTreeMap;

/// The field that expands to one argv item per changed directory (qg_common.CHANGED_DIRS).
pub const CHANGED_DIRS: &str = "changed_dirs";
/// The field of the coverage run's report directory (qg_common.REPORT_DIR).
pub const REPORT_DIR: &str = "report_dir";

/// One piece of a template: literal text (braces already unescaped) or a `{name}` field.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Seg {
    Lit(String),
    Field(String),
}

/// Splits a template into literal text and fields. A lone brace, an empty field name or a field with a brace in it is
/// an error, the same things str.format refuses.
pub fn parse(template: &str) -> Result<Vec<Seg>, String> {
    let mut segments = Vec::new();
    let mut literal = String::new();
    let mut rest = template;
    while let Some(at) = rest.find(['{', '}']) {
        literal.push_str(&rest[..at]);
        let tail = &rest[at..];
        if let Some(after) = tail.strip_prefix("{{") {
            literal.push('{');
            rest = after;
            continue;
        }
        if let Some(after) = tail.strip_prefix("}}") {
            literal.push('}');
            rest = after;
            continue;
        }
        if tail.starts_with('}') {
            return Err(format!("a '}}' without its '{{' in {template:?}"));
        }
        let Some(close) = tail.find('}') else {
            return Err(format!("a '{{' without its '}}' in {template:?}"));
        };
        let name = &tail[1..close];
        if name.is_empty() || name.contains('{') {
            return Err(format!("a '{{' without its '}}' in {template:?}"));
        }
        if !literal.is_empty() {
            segments.push(Seg::Lit(std::mem::take(&mut literal)));
        }
        segments.push(Seg::Field(name.to_string()));
        rest = &tail[close + 1..];
    }
    literal.push_str(rest);
    if !literal.is_empty() {
        segments.push(Seg::Lit(literal));
    }
    Ok(segments)
}

/// The field names a template uses, in order.
pub fn names(template: &str) -> Result<Vec<String>, String> {
    Ok(parse(template)?
        .into_iter()
        .filter_map(|seg| match seg {
            Seg::Field(name) => Some(name),
            Seg::Lit(_) => None,
        })
        .collect())
}

/// The template with every field filled from `values`; a field `values` lacks is an error.
pub fn fill(template: &str, values: &BTreeMap<String, String>) -> Result<String, String> {
    let mut out = String::new();
    for seg in parse(template)? {
        match seg {
            Seg::Lit(text) => out.push_str(&text),
            Seg::Field(name) => match values.get(&name) {
                Some(value) => out.push_str(value),
                None => return Err(format!("unknown placeholder {{{name}}}")),
            },
        }
    }
    Ok(out)
}

/// qg_common.expandCoverage: an argv item that uses {changed_dirs} becomes one item per directory, the others fill once.
pub fn expand_argv(argv: &[String], values: &BTreeMap<String, String>, dirs: &[String]) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    for item in argv {
        if names(item)?.iter().any(|name| name == CHANGED_DIRS) {
            for dir in dirs {
                let mut with_dir = values.clone();
                with_dir.insert(CHANGED_DIRS.to_string(), dir.clone());
                out.push(fill(item, &with_dir)?);
            }
        } else {
            out.push(fill(item, values)?);
        }
    }
    Ok(out)
}
