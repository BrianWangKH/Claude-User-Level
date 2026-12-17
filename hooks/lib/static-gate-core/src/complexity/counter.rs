//! Decision counting: keywords, boolean operators and profile decision patterns.

use super::*;

pub(super) enum DecisionPattern {
    Regex(Regex),
    TsTernary,
    PyCase,
}
pub(super) struct Counter {
    words: Vec<Regex>,
    ops: Vec<Regex>,
    patterns: Vec<DecisionPattern>,
    py_guard: Option<Regex>,
}
pub(super) fn py_case_is_clause(t: &str) -> bool {
    let t = t.trim_start();
    let Some(first) = t.chars().next() else {
        return false;
    };
    if "=.,)]}:+/%&|^<>@!".contains(first) {
        return false;
    }
    !["in", "if", "else", "and", "or", "is", "not", "for"]
        .iter()
        .any(|w| {
            t == *w
                || t.strip_prefix(*w).is_some_and(|tail| {
                    !tail
                        .chars()
                        .next()
                        .is_some_and(|c| c.is_alphanumeric() || c == '_')
                })
        })
}
impl Counter {
    pub(super) fn new(p: &Value) -> Result<Self, ComplexityError> {
        let words = strings(p, "decisions")
            .into_iter()
            .map(|w| rx(&format!(r"\b{}\b", regex::escape(&w))))
            .collect::<Result<_, _>>()?;
        let ops = strings(p, "bool_ops")
            .into_iter()
            .map(|op| {
                let pat = if op.chars().all(|c| c.is_alphanumeric() || c == '_') {
                    format!(r"\b{}\b", regex::escape(&op))
                } else {
                    regex::escape(&op)
                };
                rx(&pat)
            })
            .collect::<Result<_, _>>()?;
        let mut patterns = Vec::new();
        if let Some(ps) = p.get("decision_patterns").and_then(Value::as_array) {
            for x in ps {
                let pat = x
                    .as_str()
                    .ok_or_else(|| err("decision_patterns must contain strings"))?;
                if pat.contains("(?<!\\?)") {
                    patterns.push(DecisionPattern::TsTernary);
                } else if pat.contains("case") && getstr(p, "body") == Some("indent") {
                    patterns.push(DecisionPattern::PyCase);
                } else {
                    patterns.push(DecisionPattern::Regex(rx(pat)?));
                }
            }
        }
        let py_guard =
            if getstr(p, "body") == Some("indent") && p.get("decision_patterns").is_some() {
                Some(rx(r"^\s*case\s+[^:\n]*?\s+(if)\b")?)
            } else {
                None
            };
        Ok(Self {
            words,
            ops,
            patterns,
            py_guard,
        })
    }
    pub(super) fn count(&self, text: &str) -> usize {
        let owned = self.py_guard.as_ref().map(|guard| {
            // Python source ends a line at \n, \r\n or \r (the tokenizer), not at the other splitlines boundaries.
            text.split(['\r', '\n'])
                .map(|line| {
                    let Some(captures) = guard.captures(line) else {
                        return line.to_owned();
                    };
                    let case = line.trim_start().strip_prefix("case").unwrap_or("");
                    let tail = case.trim_start();
                    let valid_start = case.chars().next().is_some_and(char::is_whitespace);
                    let valid_end = tail.contains(':')
                        || tail
                            .trim_end()
                            .chars()
                            .last()
                            .is_some_and(|c| "([{,".contains(c));
                    if !valid_start || !valid_end || !py_case_is_clause(tail) {
                        return line.to_owned();
                    }
                    let Some(m) = captures.get(1) else {
                        return line.to_owned();
                    };
                    let mut chars: Vec<char> = line.chars().collect();
                    let start = line[..m.start()].chars().count();
                    let end = line[..m.end()].chars().count();
                    chars[start..end].fill(' ');
                    chars.into_iter().collect()
                })
                .collect::<Vec<_>>()
                .join("\n")
        });
        let word_text = owned.as_deref().unwrap_or(text);
        let mut n: usize = self
            .words
            .iter()
            .map(|r| r.find_iter(word_text).count())
            .sum();
        n += self
            .ops
            .iter()
            .map(|r| r.find_iter(text).count())
            .sum::<usize>();
        for p in &self.patterns {
            match p {
                DecisionPattern::Regex(r) => n += r.find_iter(text).count(),
                DecisionPattern::TsTernary => {
                    let b = text.as_bytes();
                    for i in 0..b.len() {
                        if b[i] == b'?'
                            && (i == 0 || b[i - 1] != b'?')
                            && (i + 1 == b.len() || !b"?.:,)".contains(&b[i + 1]))
                        {
                            n += 1;
                        }
                    }
                }
                DecisionPattern::PyCase => {
                    for l in text.split(['\r', '\n']) {
                        let line = l.trim_start();
                        if let Some(after_case) = line.strip_prefix("case") {
                            if after_case.chars().next().is_some_and(char::is_whitespace) {
                                let t = after_case.trim_start();
                                let clause_end = t.contains(':')
                                    || t.trim_end()
                                        .chars()
                                        .last()
                                        .is_some_and(|c| "([{,".contains(c));
                                if clause_end && py_case_is_clause(t) {
                                    n += 1;
                                }
                            }
                        }
                    }
                }
            }
        }
        n
    }
}
#[cfg(test)]
pub(super) fn count_tokens(text: &str, p: &Value) -> Result<usize, ComplexityError> {
    Ok(Counter::new(p)?.count(text))
}
