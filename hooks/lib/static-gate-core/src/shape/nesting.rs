//! Block nesting depth of one function body: indentation-bodied languages (Python) and brace-bodied ones (Go,
//! TypeScript). Ported from the retired static gate's nesting rule; the block words come from the language profile
//! (`nesting_blocks`, `nesting_continue`).

use serde_json::Value;
use std::collections::HashSet;

fn word_set(profile: &Value, key: &str) -> HashSet<String> {
    profile
        .get(key)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}

/// The deepest nesting of the block statements in `lines` (the body of an indentation-bodied function).
fn indent_nesting(lines: &[&str], profile: &Value) -> usize {
    let blocks = word_set(profile, "nesting_blocks");
    let cont = word_set(profile, "nesting_continue");
    let mut stack: Vec<(usize, bool)> = Vec::new();
    let mut best = 0;
    for (indent, text) in statements(lines) {
        let word = if first_word(&text) == "async" {
            first_word(text.trim_start().strip_prefix("async").unwrap_or(&text))
        } else {
            first_word(&text)
        };
        let is_head = top_colon(&text);
        let mut sibling = None;
        while stack.last().is_some_and(|(i, _)| *i >= indent) {
            let x = stack.pop().unwrap();
            if x.0 == indent {
                sibling = Some(x.1);
            }
        }
        if is_head && (blocks.contains(word) || cont.contains(word)) {
            let opens = blocks.contains(word) || (sibling.unwrap_or(false) && cont.contains(word));
            stack.push((indent, opens));
            best = best.max(stack.iter().filter(|x| x.1).count());
        }
    }
    best
}

/// True when a line ends in an operator or separator, so the statement goes on to the next line.
fn line_continues(s: &str) -> bool {
    let s = s.trim_end();
    [",", "&", "|", "+", "-", "*", "/", "(", "=", "<", ">", "!", "."]
        .iter()
        .any(|c| s.ends_with(c))
        && !s.ends_with("++")
        && !s.ends_with("--")
}

/// The deepest nesting of the block statements in `lines` (the body of a brace-bodied function).
fn brace_nesting(lines: &[&str], profile: &Value) -> usize {
    let blocks = word_set(profile, "nesting_blocks");
    let cont = word_set(profile, "nesting_continue");
    let mut stack: Vec<(bool, i32)> = Vec::new();
    let mut levels = 0usize;
    let mut best = 0;
    let mut statement = String::new();
    let mut last_closed = false;
    let mut parens = 0i32;
    for line in lines {
        for c in line.chars() {
            if c == '{' {
                let word = first_word(&statement);
                let opens = blocks.contains(word) || (cont.contains(word) && last_closed);
                stack.push((opens, parens));
                parens = 0;
                statement.clear();
                levels += usize::from(opens);
                best = best.max(levels);
            } else if c == '}' {
                if let Some((closed, p)) = stack.pop() {
                    last_closed = closed;
                    parens = p;
                    levels = levels.saturating_sub(usize::from(closed));
                }
                statement.clear();
            } else {
                parens += match c {
                    '(' => 1,
                    ')' => -1,
                    _ => 0,
                };
                statement.push(c);
            }
        }
        if parens <= 0 && !line_continues(line) {
            statement.clear();
        }
    }
    best
}

/// The deepest block nesting of one function body, by the language's body style.
pub(super) fn nesting(lines: &[&str], profile: &Value) -> usize {
    if profile.get("body").and_then(Value::as_str) == Some("indent") {
        indent_nesting(lines, profile)
    } else {
        brace_nesting(lines, profile)
    }
}

/// The statements of an indentation-bodied body: (indent, text), with continuation lines joined to their statement.
fn statements(lines: &[&str]) -> Vec<(usize, String)> {
    let mut out: Vec<(usize, String)> = Vec::new();
    let mut depth = 0i32;
    let mut continued = false;
    for line in lines {
        if line.trim().is_empty() {
            continue;
        }
        if depth <= 0 && !continued {
            out.push((indentation(line), line.trim().to_owned()));
        } else if let Some(last) = out.last_mut() {
            last.1.push(' ');
            last.1.push_str(line.trim());
        }
        depth += delta(line);
        continued = line.trim_end().ends_with('\\');
    }
    out
}

fn indentation(s: &str) -> usize {
    s.chars().take_while(|c| *c == ' ' || *c == '\t').count()
}

/// The bracket balance of one line: opening brackets minus closing ones.
fn delta(line: &str) -> i32 {
    line.chars()
        .map(|c| match c {
            '(' | '[' | '{' => 1,
            ')' | ']' | '}' => -1,
            _ => 0,
        })
        .sum()
}

/// True when the statement has a colon outside any bracket (a block head such as `if x:`).
fn top_colon(s: &str) -> bool {
    let mut depth = 0i32;
    for c in s.chars() {
        if c == ':' && depth == 0 {
            return true;
        }
        depth += match c {
            '(' | '[' | '{' => 1,
            ')' | ']' | '}' => -1,
            _ => 0,
        };
    }
    false
}

fn first_word(s: &str) -> &str {
    s.trim_start()
        .split(|c: char| !c.is_alphanumeric() && c != '_')
        .next()
        .unwrap_or("")
}
