//! Function and class header recognition for the profile-driven analyzer.

use super::*;

pub(super) fn matching_close(pattern: &str, open: usize) -> Option<usize> {
    let bytes = pattern.as_bytes();
    let mut depth = 0usize;
    let mut escaped = false;
    let mut in_class = false;
    for (i, &b) in bytes.iter().enumerate().skip(open) {
        if escaped {
            escaped = false;
            continue;
        }
        if b == b'\\' {
            escaped = true;
            continue;
        }
        if in_class {
            if b == b']' {
                in_class = false;
            }
            continue;
        }
        match b {
            b'[' => in_class = true,
            b'(' => depth += 1,
            b')' => {
                depth = depth.checked_sub(1)?;
                if depth == 0 {
                    return Some(i);
                }
            }
            _ => {}
        }
    }
    None
}
pub(super) fn contains_lookaround(pattern: &str) -> bool {
    ["(?=", "(?!", "(?<=", "(?<!"]
        .iter()
        .any(|marker| pattern.contains(marker))
}

pub(super) fn transform_ts_pattern(pattern: &str) -> Result<(String, Vec<String>), ComplexityError> {
    let mut transformed = pattern.to_owned();
    let mut forbidden = Vec::new();
    if let Some(start) = transformed.find("(?!(?:") {
        let close = transformed[start..]
            .find(r")\b)")
            .map(|offset| start + offset)
            .ok_or_else(|| err("unsupported TypeScript negative lookahead"))?;
        let list_start = start + "(?!(?:".len();
        forbidden = transformed[list_start..close]
            .split('|')
            .map(str::to_owned)
            .collect();
        let after = close + r")\b)".len();
        transformed.replace_range(start..after, "");
    }
    if let Some(start) = transformed.find("(?=") {
        let close = matching_close(&transformed, start)
            .ok_or_else(|| err("unsupported TypeScript suffix lookahead"))?;
        if close + 1 != transformed.len() || contains_lookaround(&transformed[start + 3..close]) {
            return Err(err("unsupported TypeScript lookahead placement"));
        }
        let suffix = transformed[start + 3..close].to_owned();
        transformed.replace_range(start..=close, &format!("(?:{suffix})"));
    }
    if contains_lookaround(&transformed) {
        return Err(err("unsupported TypeScript regex lookaround"));
    }
    Ok((transformed, forbidden))
}

pub(super) struct HeaderPattern {
    regex: Regex,
    forbidden: Vec<String>,
}
pub(super) fn header_patterns(p: &Value) -> Result<Vec<HeaderPattern>, ComplexityError> {
    let f = p
        .get("function")
        .ok_or_else(|| err("language profile missing function"))?;
    let pats: Vec<&str> = match f {
        Value::String(x) => vec![x],
        Value::Array(a) => a
            .iter()
            .map(|v| {
                v.as_str()
                    .ok_or_else(|| err("function patterns must be strings"))
            })
            .collect::<Result<_, _>>()?,
        _ => return Err(err("function must be a string or array")),
    };
    pats.into_iter()
        .map(|pat| {
            let (source, forbidden) = if is_ts(p) && pat.contains("(?") {
                transform_ts_pattern(pat)?
            } else {
                (pat.to_owned(), Vec::new())
            };
            let regex = Regex::new(&source)
                .map_err(|e| err(format!("invalid function regex {pat:?}: {e}")))?;
            Ok(HeaderPattern { regex, forbidden })
        })
        .collect()
}
pub(super) fn header_match(line: &str, patterns: &[HeaderPattern]) -> Option<(String, usize)> {
    for p in patterns {
        if let Some(c) = p.regex.captures(line) {
            if let Some(m) = c.get(1) {
                let name_start = line.get(m.start()..)?;
                if p.forbidden.iter().any(|word| {
                    name_start.strip_prefix(word).is_some_and(|tail| {
                        !tail
                            .chars()
                            .next()
                            .is_some_and(|c| c.is_alphanumeric() || c == '_')
                    })
                }) {
                    continue;
                }
                return Some((m.as_str().into(), m.end()));
            }
        }
    }
    None
}
/// Byte offset immediately after the function name, matching qg_shape's parameter scan boundary.
pub fn header_name_end(line: &str, p: &Value) -> Result<Option<usize>, ComplexityError> {
    let patterns = header_patterns(p)?;
    Ok(header_match(line, &patterns).map(|(_, end)| end))
}
pub(super) fn class_name(line: &str, re: Option<&Regex>) -> Option<String> {
    re?.captures(line)?.get(1).map(|m| m.as_str().into())
}
pub(super) fn decorator_starts(
    lines: &[String],
    p: &Value,
) -> Result<std::collections::HashMap<usize, usize>, ComplexityError> {
    let mut out = std::collections::HashMap::new();
    let Some(pat) = getstr(p, "decorator") else {
        return Ok(out);
    };
    let re = rx(pat)?;
    for (i, l) in lines.iter().enumerate() {
        if re.is_match(l) {
            let mut end = i;
            let mut depth = bracket_delta(l);
            while depth > 0 && end + 1 < lines.len() {
                end += 1;
                depth += bracket_delta(&lines[end]);
            }
            out.insert(end, i);
        }
    }
    Ok(out)
}
pub(super) fn header_start(
    lines: &[String],
    i: usize,
    starts: &std::collections::HashMap<usize, usize>,
) -> usize {
    let mut head = i;
    let mut k = i as isize - 1;
    while k >= 0 {
        let n = k as usize;
        if lines[n].trim().is_empty() {
            k -= 1;
        } else if let Some(first) = starts.get(&n) {
            head = *first;
            k = *first as isize - 1;
        } else {
            break;
        }
    }
    head
}
