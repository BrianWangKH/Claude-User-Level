//! Block extents: indentation-based (Python-like) and brace-based bodies.

use super::*;

pub fn bracket_delta(line: &str) -> i32 {
    line.chars()
        .map(|c| {
            if "([{".contains(c) {
                1
            } else if ")]}".contains(c) {
                -1
            } else {
                0
            }
        })
        .sum()
}
pub(super) fn indent_of(line: &str) -> usize {
    line.chars().take_while(|c| *c == ' ' || *c == '\t').count()
}
pub(super) fn indent_end(lines: &[String], start: usize) -> usize {
    let base = indent_of(&lines[start]);
    let mut depth = 0;
    let mut i = start;
    loop {
        depth += bracket_delta(&lines[i]);
        if depth <= 0 || i + 1 >= lines.len() {
            break;
        }
        i += 1;
    }
    let mut end = i;
    for (j, line) in lines.iter().enumerate().skip(i + 1) {
        if line.trim().is_empty() {
            continue;
        }
        if indent_of(line) <= base && depth <= 0 {
            break;
        }
        depth += bracket_delta(line);
        end = j;
    }
    end
}
pub(super) fn brace_end(lines: &[String], start: usize, p: &Value) -> usize {
    let type_prev: Vec<char> = getstr(p, "type_brace_prev").unwrap_or("").chars().collect();
    let type_words = strings(p, "type_literal_words");
    let bodyless = getstr(p, "bodyless_end").and_then(|x| x.chars().next());
    let mut depth = 0;
    let mut parens = 0;
    let mut skipping = 0;
    let mut opened = false;
    let mut word = String::new();
    let mut last = String::new();
    let mut before = ' ';
    for (li, line) in lines.iter().enumerate().skip(start) {
        for c in line.chars() {
            if skipping > 0 {
                if c == '{' {
                    skipping += 1
                } else if c == '}' {
                    skipping -= 1
                }
            } else if c == '(' {
                parens += 1
            } else if c == ')' {
                parens = (parens - 1).max(0)
            } else if Some(c) == bodyless && !opened && parens == 0 {
                return li;
            } else if c == '{' {
                let lit = !opened
                    && (parens > 0
                        || type_prev.contains(&before)
                        || type_words.iter().any(|w| w == &word || w == &last));
                if lit {
                    skipping = 1
                } else {
                    depth += 1;
                    opened = true;
                }
            } else if c == '}' {
                depth -= 1;
                if opened && depth == 0 {
                    return li;
                }
            }
            if c.is_alphanumeric() || c == '_' {
                word.push(c);
            } else if c.is_whitespace() {
                if !word.is_empty() {
                    last = std::mem::take(&mut word);
                }
            } else {
                word.clear();
                last.clear();
            }
            if !c.is_whitespace() {
                before = c;
            }
        }
    }
    lines.len().saturating_sub(1)
}
