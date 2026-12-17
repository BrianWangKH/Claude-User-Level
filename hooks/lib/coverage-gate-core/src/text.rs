//! Python behaviour the gate's messages and report parsers depend on: str.splitlines, int(), os.path.normpath,
//! os.path.join and os.path.relpath (posix). Everything is lexical; no file system access.

use std::fmt;

/// Input the Python gate would have raised on (a ValueError, or a path that needs the process's working directory).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InputError(pub String);

impl fmt::Display for InputError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for InputError {}

/// Python str.splitlines(): the line boundaries are \n, \r, \r\n, \v, \f, U+001C to U+001E, U+0085, U+2028 and U+2029
/// (not U+001F); a final boundary starts no empty last line. Copied from static-gate-core's complexity::splitlines so
/// this crate does not depend on static-gate-core; the parity test checks the two agree.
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

/// Python's isspace, as str.strip, int() and re's \s see it: Unicode White_Space plus U+001C to U+001F.
pub fn py_isspace(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

/// The Unicode decimal digits (general category Nd) as Python's unicodedata has them here (Unicode 15.0.0, the version
/// of the python3 the gate runs): runs of consecutive code points (first, last). Each run starts at digit zero, so a
/// digit's value is its offset from the run's first code point, modulo ten. Generated with
/// `unicodedata.category(chr(cp)) == "Nd"` over every code point, runs grouped, each digit checked against
/// `unicodedata.decimal`.
const DECIMAL_RUNS: &[(u32, u32)] = &[
    (0x30, 0x39),
    (0x660, 0x669),
    (0x6F0, 0x6F9),
    (0x7C0, 0x7C9),
    (0x966, 0x96F),
    (0x9E6, 0x9EF),
    (0xA66, 0xA6F),
    (0xAE6, 0xAEF),
    (0xB66, 0xB6F),
    (0xBE6, 0xBEF),
    (0xC66, 0xC6F),
    (0xCE6, 0xCEF),
    (0xD66, 0xD6F),
    (0xDE6, 0xDEF),
    (0xE50, 0xE59),
    (0xED0, 0xED9),
    (0xF20, 0xF29),
    (0x1040, 0x1049),
    (0x1090, 0x1099),
    (0x17E0, 0x17E9),
    (0x1810, 0x1819),
    (0x1946, 0x194F),
    (0x19D0, 0x19D9),
    (0x1A80, 0x1A89),
    (0x1A90, 0x1A99),
    (0x1B50, 0x1B59),
    (0x1BB0, 0x1BB9),
    (0x1C40, 0x1C49),
    (0x1C50, 0x1C59),
    (0xA620, 0xA629),
    (0xA8D0, 0xA8D9),
    (0xA900, 0xA909),
    (0xA9D0, 0xA9D9),
    (0xA9F0, 0xA9F9),
    (0xAA50, 0xAA59),
    (0xABF0, 0xABF9),
    (0xFF10, 0xFF19),
    (0x104A0, 0x104A9),
    (0x10D30, 0x10D39),
    (0x11066, 0x1106F),
    (0x110F0, 0x110F9),
    (0x11136, 0x1113F),
    (0x111D0, 0x111D9),
    (0x112F0, 0x112F9),
    (0x11450, 0x11459),
    (0x114D0, 0x114D9),
    (0x11650, 0x11659),
    (0x116C0, 0x116C9),
    (0x11730, 0x11739),
    (0x118E0, 0x118E9),
    (0x11950, 0x11959),
    (0x11C50, 0x11C59),
    (0x11D50, 0x11D59),
    (0x11DA0, 0x11DA9),
    (0x11F50, 0x11F59),
    (0x16A60, 0x16A69),
    (0x16AC0, 0x16AC9),
    (0x16B50, 0x16B59),
    (0x1D7CE, 0x1D7FF),
    (0x1E140, 0x1E149),
    (0x1E2F0, 0x1E2F9),
    (0x1E4F0, 0x1E4F9),
    (0x1E950, 0x1E959),
    (0x1FBF0, 0x1FBF9),
];

/// The value 0 to 9 of a Unicode decimal digit (see DECIMAL_RUNS), or None for any other character.
fn decimal_value(c: char) -> Option<u32> {
    let cp = c as u32;
    let index = DECIMAL_RUNS.partition_point(|&(_, last)| last < cp);
    let &(first, last) = DECIMAL_RUNS.get(index)?;
    (first <= cp && cp <= last).then(|| (cp - first) % 10)
}

/// Python int() of a decimal string (base 10): surrounding whitespace and an optional sign, then digits, where a single
/// underscore may sit between two digits. Any Unicode decimal digit counts. The value saturates at the i128 bounds
/// (a hit count beyond them keeps every comparison with zero and with the other counts' order it had).
pub fn py_int(text: &str) -> Option<i128> {
    // int() strips the characters of Unicode White_Space (the set Python's int() accepts, probed on every code point:
    // U+001C to U+001F are not stripped there, unlike in str.strip).
    let body = text.trim_matches(char::is_whitespace);
    let (negative, digits) = match body.chars().next() {
        Some('-') => (true, &body[1..]),
        Some('+') => (false, &body[1..]),
        _ => (false, body),
    };
    let mut value: i128 = 0;
    let mut digit_seen = false;
    let mut after_underscore = false;
    for c in digits.chars() {
        if c == '_' {
            if !digit_seen || after_underscore {
                return None;
            }
            after_underscore = true;
            continue;
        }
        let digit = i128::from(decimal_value(c)?);
        value = if negative {
            value.saturating_mul(10).saturating_sub(digit)
        } else {
            value.saturating_mul(10).saturating_add(digit)
        };
        digit_seen = true;
        after_underscore = false;
    }
    if !digit_seen || after_underscore {
        return None;
    }
    Some(value)
}

/// posixpath.join for two strings: an absolute `rel` or an empty `base` gives `rel`.
pub fn join(base: &str, rel: &str) -> String {
    if rel.starts_with('/') || base.is_empty() {
        rel.to_string()
    } else if base.ends_with('/') {
        format!("{base}{rel}")
    } else {
        format!("{base}/{rel}")
    }
}

/// posixpath.normpath: drops "." and empty components, resolves ".." lexically, keeps leading slashes, "." when empty.
pub fn normpath(path: &str) -> String {
    if path.is_empty() {
        return ".".to_string();
    }
    let initial = if !path.starts_with('/') {
        0
    } else if path.starts_with("//") && !path.starts_with("///") {
        2
    } else {
        1
    };
    let mut parts: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        if comp.is_empty() || comp == "." {
            continue;
        }
        if comp != ".." || (initial == 0 && parts.is_empty()) || parts.last() == Some(&"..") {
            parts.push(comp);
        } else if !parts.is_empty() {
            parts.pop();
        }
    }
    let out = format!("{}{}", "/".repeat(initial), parts.join("/"));
    if out.is_empty() {
        ".".to_string()
    } else {
        out
    }
}

/// posixpath.relpath(path, start) for two absolute paths (both normalized lexically). A relative input needs the
/// process's working directory, which this pure module never reads, so it is refused.
pub fn relpath(path: &str, start: &str) -> Result<String, InputError> {
    if !path.starts_with('/') || !start.starts_with('/') {
        return Err(InputError(format!(
            "relative path {path:?} against {start:?}: both must be absolute"
        )));
    }
    let target = normpath(path);
    let base = normpath(start);
    let target_parts: Vec<&str> = target.split('/').filter(|p| !p.is_empty()).collect();
    let base_parts: Vec<&str> = base.split('/').filter(|p| !p.is_empty()).collect();
    let common = target_parts
        .iter()
        .zip(base_parts.iter())
        .take_while(|(a, b)| a == b)
        .count();
    let mut rel: Vec<&str> = vec![".."; base_parts.len() - common];
    rel.extend(&target_parts[common..]);
    Ok(if rel.is_empty() {
        ".".to_string()
    } else {
        rel.join("/")
    })
}
