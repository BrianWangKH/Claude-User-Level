//! Python str.splitlines() line splitting, used for every line number of the analysis.

/// Python str.splitlines(): the line boundaries are \n, \r, \r\n, \v, \f, U+001C to U+001E, U+0085, U+2028 and U+2029
/// (not U+001F); a final boundary starts no empty last line. Every line number of the analysis uses this split, as
/// qg_complexity.genericFunctions and qg_shape do.
pub fn splitlines(text: &str) -> Vec<&str> {
    let is_break = |c: char| {
        matches!(
            c,
            '\n' | '\r'
                | '\x0b'
                | '\x0c'
                | '\x1c'
                | '\x1d'
                | '\x1e'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        )
    };
    let mut out = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if !is_break(c) {
            continue;
        }
        out.push(&text[start..i]);
        let mut end = i + c.len_utf8();
        if c == '\r' {
            if let Some(&(_, '\n')) = chars.peek() {
                chars.next();
                end += 1;
            }
        }
        start = end;
    }
    if start < text.len() {
        out.push(&text[start..]);
    }
    out
}
