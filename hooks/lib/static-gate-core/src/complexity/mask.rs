//! Comment and literal masking: blanks comment and string contents, keeping offsets and newlines.

use super::*;

#[derive(Clone, Debug)]
pub(super) struct Span {
    pub(super) start: usize,
    pub(super) end: usize,
    pub(super) string: bool,
    pub(super) opening: usize,
}
pub(super) fn comment_span(c: &[char], i: usize, p: &Value) -> Option<(usize, usize)> {
    let n = c.len();
    if let Some(mark) = getstr(p, "line_comment").filter(|s| !s.is_empty()) {
        if starts(c, i, mark) {
            let end = (i..n).find(|&k| c[k] == '\n').unwrap_or(n);
            return Some((i, end));
        }
    }
    if let Some(a) = p
        .get("block_comment")
        .and_then(Value::as_array)
        .and_then(|a| Some((a.first()?.as_str()?, a.get(1)?.as_str()?)))
    {
        if starts(c, i, a.0) {
            let mut j = i + chars(a.0).len();
            while j < n && !starts(c, j, a.1) {
                j += 1;
            }
            if j < n {
                j += chars(a.1).len();
            }
            return Some((i, j));
        }
    }
    None
}
pub(super) fn regex_end(c: &[char], i: usize) -> Option<usize> {
    let mut j = i + 1;
    let mut class = false;
    while j < c.len() && c[j] != '\n' {
        if c[j] == '\\' && c.get(j + 1) != Some(&'\n') {
            j += 2;
            continue;
        }
        if c[j] == '[' {
            class = true;
        } else if c[j] == ']' {
            class = false;
        } else if c[j] == '/' && !class {
            return Some(j + 1);
        }
        j += 1;
    }
    None
}
/// Python's isspace (str.isspace, and re's \s for str): Unicode White_Space plus U+001C to U+001F.
pub fn py_isspace(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}
/// The character of a one-character string; None for any other length (Python compares a character with a whole string).
pub(super) fn single_char(s: &str) -> Option<char> {
    let mut it = s.chars();
    match (it.next(), it.next()) {
        (Some(c), None) => Some(c),
        _ => None,
    }
}
/// qg_complexity.stringEnd: the index where the literal whose contents start at `start` ends: its closing quote, the
/// newline when `line_bound`, or the end of the text (possibly one past it after a trailing escape).
pub(super) fn string_end(
    c: &[char],
    start: usize,
    quote: &str,
    escape: Option<char>,
    line_bound: bool,
) -> usize {
    let mut j = start;
    while j < c.len() && !starts(c, j, quote) {
        if escape == Some(c[j]) {
            j += 1;
        } else if line_bound && c[j] == '\n' {
            break;
        }
        j += 1;
    }
    j
}
/// qg_complexity.opensRegex: whether a slash at i opens a regex literal, i.e. the last non-space character before it in
/// `out` (comments and strings already blanked) is one of `allowed`, or there is none.
pub(super) fn opens_regex(out: &[char], i: usize, allowed: &str) -> bool {
    let mut k = i;
    while k > 0 && py_isspace(out[k - 1]) {
        k -= 1;
    }
    k == 0 || allowed.contains(out[k - 1])
}
/// qg_complexity.regexLiteral: (end, no_regex) for the slash at c[i]. A regex literal that closes on its line is blanked
/// in `out` between its slashes and `end` is the index past it (0 otherwise). A slash with no closing slash on its line
/// ends regex detection for the rest of that line: `no_regex` is the newline index, where detection resumes.
pub(super) fn regex_literal(
    c: &[char],
    out: &mut [char],
    i: usize,
    allowed: &str,
    no_regex: usize,
) -> (usize, usize) {
    if !opens_regex(out, i, allowed) {
        return (0, no_regex);
    }
    match regex_end(c, i) {
        Some(end) => {
            for x in i + 1..end - 1 {
                blank(out, x);
            }
            (end, no_regex)
        }
        None => (0, (i..c.len()).find(|&x| c[x] == '\n').unwrap_or(c.len())),
    }
}
/// qg_complexity.blankSpans: the comment and string contents, and regex literal contents, of the source, in text
/// order. Checks at each position: a comment, then a string, then a regex literal (qg_complexity.py blankSpans).
pub(super) fn blank_spans(source: &str, p: &Value) -> Vec<Span> {
    let c = chars(source);
    let mut out = c.clone();
    let mut spans = Vec::new();
    let mut quotes: Vec<String> = strings(p, "strings")
        .into_iter()
        .filter(|q| !q.is_empty())
        .collect();
    quotes.sort_by_key(|q| std::cmp::Reverse(q.chars().count()));
    let raw = strings(p, "raw_strings");
    let multiline = strings(p, "multiline_strings");
    let escape = getstr(p, "escape").and_then(single_char);
    let prev = getstr(p, "regex_literal_prev").unwrap_or("");
    let mut i = 0;
    let mut no_regex = 0;
    while i < c.len() {
        if let Some((a, b)) = comment_span(&c, i, p) {
            for k in a..b {
                blank(&mut out, k);
            }
            spans.push(Span {
                start: a,
                end: b,
                string: false,
                opening: a,
            });
            i = b;
            continue;
        }
        if let Some(q) = quotes.iter().find(|q| starts(&c, i, q)) {
            let qlen = q.chars().count();
            let plain = !raw.contains(q);
            let line_bound = plain && qlen == 1 && !multiline.contains(q);
            let j = string_end(
                &c,
                i + qlen,
                q,
                if plain { escape } else { None },
                line_bound,
            );
            let content_end = j.min(c.len());
            for x in i + qlen..content_end {
                blank(&mut out, x);
            }
            spans.push(Span {
                start: i + qlen,
                end: content_end,
                string: true,
                opening: i,
            });
            i = (j + qlen).min(c.len());
            continue;
        }
        if !prev.is_empty() && c[i] == '/' && i >= no_regex {
            let (end, next_no_regex) = regex_literal(&c, &mut out, i, prev, no_regex);
            no_regex = next_no_regex;
            if end > 0 {
                spans.push(Span {
                    start: i + 1,
                    end: end - 1,
                    string: false,
                    opening: i,
                });
                i = end;
                continue;
            }
        }
        i += 1;
    }
    spans
}
pub(super) fn blanked(source: &str, spans: &[Span]) -> String {
    let mut o = chars(source);
    for s in spans {
        for i in s.start..s.end.min(o.len()) {
            blank(&mut o, i);
        }
    }
    o.into_iter().collect()
}
/// Mask comments and literal contents, preserving all newlines and character offsets.
pub fn mask(source: &str, p: &Value) -> String {
    blanked(source, &blank_spans(source, p))
}
/// Literal content ranges (excluding quotes and comments), in UTF-8 byte offsets for slicing.
pub fn string_spans(source: &str, p: &Value) -> Vec<(usize, usize)> {
    let char_to_byte: Vec<usize> = source
        .char_indices()
        .map(|(i, _)| i)
        .chain(std::iter::once(source.len()))
        .collect();
    blank_spans(source, p)
        .into_iter()
        .filter(|s| s.string)
        .filter_map(|s| Some((*char_to_byte.get(s.start)?, *char_to_byte.get(s.end)?)))
        .collect()
}
