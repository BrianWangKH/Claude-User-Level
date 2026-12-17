//! A profile's regex (qg_mutate's `negation`, and the word and literal patterns of bool_swap and literals), with the
//! lookaround form the profiles use: an optional leading `(?<!X)`, the core, an optional trailing `(?!Y)`, where X and
//! Y each match one character. The regex crate has no lookaround, so the guards are checked here, on the characters
//! beside each match. Any other lookaround is an error (the language is refused, never matched wrongly).

use crate::text::Text;
use regex::Regex;

pub struct Pattern {
    core: Regex,
    /// `(?<!X)`: the character before a match must not match X.
    behind: Option<Regex>,
    /// `(?!Y)`: the character after a match must not match Y.
    ahead: Option<Regex>,
}

impl Pattern {
    /// The pattern of a profile key (see the module doc for the accepted forms).
    pub fn new(source: &str) -> Result<Pattern, String> {
        let mut rest = source;
        let mut behind = None;
        if let Some(after) = rest.strip_prefix("(?<!") {
            let (body, tail) = group_end(after, source)?;
            behind = Some(one_char(body, source)?);
            rest = tail;
        }
        let mut ahead = None;
        if let Some(at) = rest.rfind("(?!") {
            let (body, tail) = group_end(&rest[at + 3..], source)?;
            if tail.is_empty() {
                ahead = Some(one_char(body, source)?);
                rest = &rest[..at];
            }
        }
        if rest.contains("(?") {
            return Err(format!("regex {source:?} uses a lookaround this scan does not support"));
        }
        let core = Regex::new(rest).map_err(|e| format!("regex {source:?} does not compile ({e})"))?;
        Ok(Pattern { core, behind, ahead })
    }

    /// A literal, optionally as a whole word (`\b` on both sides), as qg_mutate builds its bool_swap and literal
    /// patterns.
    pub fn literal(text: &str, word: bool) -> Result<Pattern, String> {
        let escaped = regex::escape(text);
        let source = if word { format!(r"\b{escaped}\b") } else { escaped };
        let core = Regex::new(&source).map_err(|e| format!("literal {text:?} does not compile ({e})"))?;
        Ok(Pattern { core, behind: None, ahead: None })
    }

    /// Non-overlapping matches, left to right, as character spans (Python re.finditer). At a position the regex
    /// gives its leftmost-first match; a match whose neighbouring character breaks a guard is skipped, and the scan
    /// moves on one character, as the regex backtracks in Python.
    pub fn find_all(&self, text: &Text) -> Vec<(usize, usize)> {
        let mut found = Vec::new();
        let mut at = 0;
        while at <= text.char_len() {
            let Some(found_at) = self.core.find_at(&text.string, text.byte(at)) else {
                break;
            };
            let start = text.index_of_byte(found_at.start());
            if start > at {
                at = start;
                continue;
            }
            let end = text.index_of_byte(found_at.end());
            if self.allowed(text, start, end) {
                found.push((start, end));
                at = if end > start { end } else { at + 1 };
            } else {
                at += 1;
            }
        }
        found
    }

    fn allowed(&self, text: &Text, start: usize, end: usize) -> bool {
        let before_ok = match (&self.behind, start.checked_sub(1)) {
            (Some(guard), Some(index)) => !matches_char(guard, text.chars[index]),
            _ => true,
        };
        let after_ok = match (&self.ahead, text.chars.get(end)) {
            (Some(guard), Some(&next)) => !matches_char(guard, next),
            _ => true,
        };
        before_ok && after_ok
    }
}

fn matches_char(guard: &Regex, c: char) -> bool {
    let mut buf = [0u8; 4];
    guard.is_match(c.encode_utf8(&mut buf))
}

/// The body of a group whose body starts at `text`, and what follows its closing `)`. Escapes and `[...]` classes
/// are skipped, so a `)` inside them does not close the group.
fn group_end<'a>(text: &'a str, source: &str) -> Result<(&'a str, &'a str), String> {
    let mut chars = text.char_indices();
    let mut in_class = false;
    while let Some((index, c)) = chars.next() {
        match c {
            '\\' => {
                chars.next();
            }
            '[' if !in_class => in_class = true,
            ']' if in_class => in_class = false,
            ')' if !in_class => return Ok((&text[..index], &text[index + 1..])),
            _ => {}
        }
    }
    Err(format!("regex {source:?} has an unclosed lookaround"))
}

/// The regex that matches exactly the characters a lookaround body matches (one character each).
fn one_char(body: &str, source: &str) -> Result<Regex, String> {
    Regex::new(&format!("^(?:{body})$")).map_err(|e| format!("regex {source:?} has a bad lookaround ({e})"))
}
