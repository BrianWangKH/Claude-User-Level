//! Exclusion markers: the new-marker findings and the lines a marker covers
//! (qg_complexity.markedLines, with braceEnd and its BlockScan for a header that is a type or has no body).

use crate::complexity::{mask, py_isspace, splitlines};
use regex::Regex;
use serde_json::Value;
use std::collections::BTreeSet;
use std::fmt;

/// markedLines failed where the Python raises: a marker pattern that does not compile, or a masked text with fewer lines
/// than the source (Python's IndexError at masked[i], reached only on a line the marker matches).
#[derive(Clone, Debug)]
pub enum MarkedError {
    Pattern(regex::Error),
    MaskedShort { line: usize },
}

impl fmt::Display for MarkedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            MarkedError::Pattern(e) => write!(f, "{e}"),
            MarkedError::MaskedShort { line } => write!(
                f,
                "IndexError: the masked text has no line {line} (a line separator inside a comment or string)"
            ),
        }
    }
}

impl std::error::Error for MarkedError {}

/// The changed lines of one file that the caller scanned for markers: the language's marker pattern (None when the
/// language has none), the changed line numbers (1-based) and the file's text.
#[derive(Clone, Copy, Debug)]
pub struct MarkerScan<'a> {
    pub path: &'a str,
    pub marker: Option<&'a str>,
    pub lines: &'a BTreeSet<usize>,
    pub text: &'a str,
}

/// Whether the text after a marker gives a reason: after leading separators (whitespace, `:`, `-`, en and em dash)
/// some other character remains.
fn has_reason(after_marker: &str) -> bool {
    !after_marker
        .trim_start_matches(|c: char| {
            py_isspace(c) || matches!(c, ':' | '-' | '\u{2013}' | '\u{2014}')
        })
        .trim_matches(py_isspace)
        .is_empty()
}

/// markerFindings: each changed line whose marker has no reason, and one finding when the count of new markers is over
/// marker_new_max. A changed line past the end of the text is not a marker.
pub fn marker_findings(
    scans: &[MarkerScan],
    marker_new_max: i64,
) -> Result<Vec<String>, regex::Error> {
    let mut findings = Vec::new();
    let mut count: i64 = 0;
    for scan in scans {
        let Some(pattern) = scan.marker.filter(|p| !p.is_empty()) else {
            continue;
        };
        let marker = Regex::new(pattern)?;
        let source = splitlines(scan.text);
        for &number in scan.lines {
            let Some(line) = number.checked_sub(1).and_then(|i| source.get(i)) else {
                continue;
            };
            let Some(found) = marker.find(line) else {
                continue;
            };
            count += 1;
            if !has_reason(&line[found.end()..]) {
                findings.push(format!(
                    "{}:{}: exclusion marker without a reason",
                    scan.path, number
                ));
            }
        }
    }
    if count > marker_new_max {
        findings.push(format!(
            "{count} new exclusion markers; at most {marker_new_max} per change"
        ));
    }
    Ok(findings)
}

/// One exclusion-marker line of a file: its 1-based line number and whether a reason follows the marker on that line.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct MarkerOccurrence {
    pub line: usize,
    pub has_reason: bool,
}

/// Every line of the text that the profile's marker pattern matches, with has_reason as markerFindings decides it (the
/// text after the first match, past the REASON_SUFFIX separators, is not empty). Empty when the profile has no marker.
/// Like markerFindings and unlike marked_lines, it ignores marker_native: the coverage tool's own exclusion does not hide
/// the marker from this list. Matches the raw line, as markerFindings does (a marker inside a string literal counts, as it
/// does for marked_lines). The caller intersects these lines with the changed lines.
pub fn marker_occurrences(
    text: &str,
    profile: &Value,
) -> Result<Vec<MarkerOccurrence>, regex::Error> {
    let Some(pattern) = profile
        .get("marker")
        .and_then(Value::as_str)
        .filter(|p| !p.is_empty())
    else {
        return Ok(Vec::new());
    };
    let marker = Regex::new(pattern)?;
    Ok(splitlines(text)
        .iter()
        .enumerate()
        .filter_map(|(i, line)| {
            let found = marker.find(line)?;
            Some(MarkerOccurrence {
                line: i + 1,
                has_reason: has_reason(&line[found.end()..]),
            })
        })
        .collect())
}

/// The 1-based lines of a Go text that hold a `//nolint` directive: a line comment whose text after `//` (one optional
/// space) is `nolint` and then the end of the line, a space, a tab or a `:linters` suffix. Found on tree-sitter comment
/// nodes, so a string literal that holds the same text does not count. Err when the syntax tree has errors: the gate
/// can't tell what a broken parse hides, so the caller reports it instead.
pub fn nolint_lines(text: &str) -> Result<Vec<usize>, String> {
    let mut parser = tree_sitter::Parser::new();
    parser
        .set_language(&tree_sitter_go::LANGUAGE.into())
        .map_err(|e| e.to_string())?;
    let tree = parser
        .parse(text.as_bytes(), None)
        .ok_or_else(|| "syntax parse cancelled".to_string())?;
    if tree.root_node().has_error() {
        return Err("syntax tree contains errors".to_string());
    }
    let mut lines = Vec::new();
    let mut stack = vec![tree.root_node()];
    while let Some(node) = stack.pop() {
        if node.kind() == "comment" {
            let comment = text.get(node.byte_range()).unwrap_or("");
            if is_nolint_comment(comment) {
                lines.push(node.start_position().row + 1);
            }
            continue;
        }
        let mut cursor = node.walk();
        stack.extend(node.children(&mut cursor));
    }
    lines.sort_unstable();
    lines.dedup();
    Ok(lines)
}

/// Whether a Go comment's text is a `//nolint` directive (see nolint_lines).
fn is_nolint_comment(comment: &str) -> bool {
    let Some(rest) = comment.strip_prefix("//") else {
        return false;
    };
    let Some(after) = rest.strip_prefix(' ').unwrap_or(rest).strip_prefix("nolint") else {
        return false;
    };
    matches!(after.chars().next(), None | Some(' ' | '\t' | ':' | '\r'))
}

/// Whether a profile key holds a truthy value (Python's `profile.get(key)` in a condition).
fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64().is_some_and(|x| x != 0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// The lines (1-based) an exclusion marker covers: the marked line, and when the line ends in an opening brace, its
/// whole brace block. Empty when the profile has no marker or the coverage tool applies its own (marker_native).
pub fn marked_lines(text: &str, profile: &Value) -> Result<BTreeSet<usize>, MarkedError> {
    let mut out = BTreeSet::new();
    let Some(pattern) = profile
        .get("marker")
        .and_then(Value::as_str)
        .filter(|p| !p.is_empty())
    else {
        return Ok(out);
    };
    if truthy(profile.get("marker_native")) {
        return Ok(out);
    }
    let marker = Regex::new(pattern).map_err(MarkedError::Pattern)?;
    let lines = splitlines(text);
    let mut unmasked_comments = profile.clone();
    if let Some(object) = unmasked_comments.as_object_mut() {
        object.insert("line_comment".to_string(), Value::Null);
    }
    let masked_text = mask(text, &unmasked_comments);
    let masked = splitlines(&masked_text);
    let line_comment = profile
        .get("line_comment")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty());
    for (i, line) in lines.iter().enumerate() {
        if !marker.is_match(line) {
            continue;
        }
        let Some(masked_line) = masked.get(i).copied() else {
            return Err(MarkedError::MaskedShort { line: i + 1 });
        };
        let code = match line_comment {
            Some(comment) => masked_line
                .split(comment)
                .next()
                .unwrap_or("")
                .trim_end_matches(py_isspace),
            None => masked_line,
        };
        let end = if code.ends_with('{') {
            brace_end(&lines, i, profile)
        } else {
            i
        };
        out.extend(i + 1..=end + 1);
    }
    Ok(out)
}

const HEADER_KEYS: [&str; 3] = ["type_brace_prev", "bodyless_end", "type_literal_words"];

/// braceEnd: the 0-based last line of the block whose header starts at lines[start]. With a profile that has a type or
/// bodyless header key, the header is read first (BlockScan); otherwise the first brace pair that closes.
fn brace_end(lines: &[&str], start: usize, profile: &Value) -> usize {
    if HEADER_KEYS.iter().any(|key| truthy(profile.get(*key))) {
        header_brace_end(lines, start, profile)
    } else {
        plain_brace_end(lines, start)
    }
}

fn plain_brace_end(lines: &[&str], start: usize) -> usize {
    let mut depth: i64 = 0;
    let mut opened = false;
    for (i, line) in lines.iter().enumerate().skip(start) {
        for c in line.chars() {
            if c == '{' {
                depth += 1;
                opened = true;
            } else if c == '}' {
                depth -= 1;
                if opened && depth == 0 {
                    return i;
                }
            }
        }
    }
    lines.len().saturating_sub(1)
}

fn header_brace_end(lines: &[&str], start: usize, profile: &Value) -> usize {
    let mut scan = BlockScan::new(profile);
    for (i, line) in lines.iter().enumerate().skip(start) {
        if line.chars().any(|c| scan.feed(c)) {
            return i;
        }
    }
    lines.len().saturating_sub(1)
}

/// BlockScan of qg_complexity.py: a brace block read one character at a time from its header. Before the body opens, a
/// `{` inside parentheses, or after a type_brace_prev character, or after a type_literal_words word, is a literal
/// (skipped with its `}`); the bodyless_end character outside parentheses ends a declaration with no body.
struct BlockScan {
    type_prev: String,
    type_words: BTreeSet<String>,
    bodyless: Option<char>,
    depth: i64,
    parens: i64,
    skipping: i64,
    before: Option<char>,
    opened: bool,
    word: String,
    last_word: String,
}

impl BlockScan {
    fn new(profile: &Value) -> Self {
        let text = |key: &str| {
            profile
                .get(key)
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        };
        let type_words = profile
            .get("type_literal_words")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect();
        let bodyless = {
            let s = text("bodyless_end");
            let mut chars = s.chars();
            match (chars.next(), chars.next()) {
                (Some(c), None) => Some(c),
                _ => None,
            }
        };
        BlockScan {
            type_prev: text("type_brace_prev"),
            type_words,
            bodyless,
            depth: 0,
            parens: 0,
            skipping: 0,
            before: None,
            opened: false,
            word: String::new(),
            last_word: String::new(),
        }
    }

    /// Whether the block ends at c; updates the word and the previous character after the step.
    fn feed(&mut self, c: char) -> bool {
        let ended = self.step(c);
        if c.is_alphanumeric() || c == '_' {
            self.word.push(c);
        } else if c.is_whitespace() {
            if !self.word.is_empty() {
                self.last_word = std::mem::take(&mut self.word);
            }
        } else {
            self.word.clear();
            self.last_word.clear();
        }
        if !c.is_whitespace() {
            self.before = Some(c);
        }
        ended
    }

    fn step(&mut self, c: char) -> bool {
        if self.skipping != 0 {
            self.skipping += i64::from(c == '{') - i64::from(c == '}');
        } else if c == '{' {
            self.open_brace();
        } else if c == '}' {
            self.depth -= 1;
            return self.opened && self.depth == 0;
        } else if c == '(' || c == ')' {
            self.parens = (self.parens + i64::from(c == '(') - i64::from(c == ')')).max(0);
        } else if self.bodyless == Some(c) {
            return !self.opened && self.parens == 0;
        }
        false
    }

    fn open_brace(&mut self) {
        let word = if self.word.is_empty() {
            &self.last_word
        } else {
            &self.word
        };
        let literal = self.parens > 0
            || self.before.is_some_and(|b| self.type_prev.contains(b))
            || self.type_words.contains(word);
        if !self.opened && literal {
            self.skipping = 1;
        } else {
            self.depth += 1;
            self.opened = true;
        }
    }
}
