//! Interpolated-string fields: the code inside replacement fields is counted with the surrounding code.

use super::*;

pub(super) fn interpolates(source: &str, s: &Span, p: &Value) -> bool {
    let Some(r) = p.get("interpolation") else {
        return false;
    };
    if !s.string {
        return false;
    }
    let c = chars(source);
    let q: String = c[s.opening..s.start].iter().collect();
    if r.get("quotes")
        .and_then(Value::as_array)
        .is_some_and(|a| !a.iter().any(|v| v.as_str() == Some(q.as_str())))
    {
        return false;
    }
    let Some(prefix) = r.get("prefix").and_then(Value::as_str) else {
        return true;
    };
    let tail: String = c[..s.opening]
        .iter()
        .rev()
        .take(2)
        .cloned()
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .collect();
    static PREFIXES: std::sync::OnceLock<
        std::sync::Mutex<std::collections::HashMap<String, Regex>>,
    > = std::sync::OnceLock::new();
    let cache = PREFIXES.get_or_init(Default::default);
    let Ok(mut cache) = cache.lock() else {
        return false;
    };
    if !cache.contains_key(prefix) {
        if let Ok(compiled) = Regex::new(prefix) {
            cache.insert(prefix.to_owned(), compiled);
        } else {
            return false;
        }
    }
    cache.get(prefix).is_some_and(|x| x.is_match(&tail))
}
pub(super) fn field_spans(content: &str, p: &Value) -> Vec<(usize, usize)> {
    let Some(rule) = p.get("interpolation") else {
        return vec![];
    };
    let open = rule.get("open").and_then(Value::as_str).unwrap_or("{");
    let close = rule.get("close").and_then(Value::as_str).unwrap_or("}");
    let c = chars(content);
    let mut out = Vec::new();
    let mut i = 0;
    let mut depth = 0;
    let mut first = 0;
    let quotes = {
        let mut q = strings(p, "strings");
        q.sort_by_key(|s| std::cmp::Reverse(s.len()));
        q
    };
    while i < c.len() {
        if depth == 0 {
            if open.len() == 1 && starts(&c, i, &format!("{open}{open}")) {
                i += 2;
                continue;
            }
            if starts(&c, i, open) {
                depth = 1;
                first = i + open.chars().count();
                i = first;
                continue;
            }
        } else {
            if let Some(q) = quotes.iter().find(|q| starts(&c, i, q)) {
                let esc = getstr(p, "escape").and_then(|s| s.chars().next());
                let mut j = i + q.chars().count();
                while j < c.len() {
                    if starts(&c, j, q) {
                        j += q.chars().count();
                        break;
                    }
                    if esc == Some(c[j]) {
                        j = (j + 2).min(c.len());
                        continue;
                    }
                    j += 1;
                }
                i = j;
                continue;
            }
            if c[i] == '{' {
                depth += 1;
            } else if starts(&c, i, close) {
                depth -= 1;
                if depth == 0 {
                    out.push((first, i));
                    i += close.chars().count();
                    continue;
                }
            }
        }
        i += 1;
    }
    out
}
pub(super) fn counting_text(source: &str, p: &Value, spans: &[Span]) -> Result<String, ComplexityError> {
    counting_text_at(source, p, spans, 0)
}
pub(super) fn counting_text_at(
    source: &str,
    p: &Value,
    spans: &[Span],
    depth: usize,
) -> Result<String, ComplexityError> {
    if depth > 128 {
        return Err(err("interpolated string nesting exceeds 128 levels"));
    }
    let mut out = chars(&blanked(source, spans));
    if p.get("interpolation").is_none() {
        return Ok(out.into_iter().collect());
    }
    let all = chars(source);
    for s in spans {
        if !interpolates(source, s, p) {
            continue;
        }
        let content: String = all[s.start..s.end].iter().collect();
        for (a, b) in field_spans(&content, p) {
            let sub: String = chars(&content)[a..b].iter().collect();
            let nested = blank_spans(&sub, p);
            let masked = counting_text_at(&sub, p, &nested, depth + 1)?;
            let base = s.start + a;
            for (i, ch) in masked.chars().enumerate() {
                if base + i < out.len() {
                    out[base + i] = if ch.is_control() && ch != '\n' && ch != '\t' {
                        ' '
                    } else {
                        ch
                    };
                }
            }
        }
    }
    Ok(out.into_iter().collect())
}
