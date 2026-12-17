//! The comparison operators of one line: qg_mutate.py `COMPARISON` (line 18) and `comparisonMutants` (lines 27-35).
//!
//! COMPARISON is `(?<![<>=!:\-])(<=|>=|==|!=|<|>)(?![=<>\-])`. The regex crate has no lookaround, so the match is a
//! hand scan with the same semantics: at each position the guard before it is checked, then the operators are tried
//! in the order of the alternation, and the first one whose guard after it holds is the match. The scan continues
//! at the end of a match (re.finditer).

use crate::mutant::Edit;
use crate::text::Text;
use static_gate_core::complexity::py_isspace;

/// (operator, its swap) in alternation order; the swaps are qg_mutate's SWAP.
const OPERATORS: [(&str, &str); 6] = [("<=", "<"), (">=", ">"), ("==", "!="), ("!=", "=="), ("<", "<="), (">", ">=")];

/// One comparison operator found in the masked text: character span, the operator and its swap.
#[derive(Debug, PartialEq, Eq)]
pub struct Found {
    pub start: usize,
    pub end: usize,
    pub op: &'static str,
    pub swap: &'static str,
}

fn guard_before_ok(previous: Option<char>) -> bool {
    !matches!(previous, Some('<' | '>' | '=' | '!' | ':' | '-'))
}

fn guard_after_ok(next: Option<char>) -> bool {
    !matches!(next, Some('=' | '<' | '>' | '-'))
}

fn operator_at(chars: &[char], at: usize, op: &str) -> bool {
    op.chars().enumerate().all(|(k, c)| chars.get(at + k) == Some(&c))
}

/// Every COMPARISON match of the masked characters, left to right.
pub fn find(chars: &[char]) -> Vec<Found> {
    let mut found = Vec::new();
    let mut at = 0;
    while at < chars.len() {
        let previous = at.checked_sub(1).map(|i| chars[i]);
        let mut matched = None;
        if guard_before_ok(previous) {
            for &(op, swap) in &OPERATORS {
                let end = at + op.chars().count();
                if operator_at(chars, at, op) && guard_after_ok(chars.get(end).copied()) {
                    matched = Some(Found { start: at, end, op, swap });
                    break;
                }
            }
        }
        match matched {
            Some(found_here) => {
                at = found_here.end;
                found.push(found_here);
            }
            None => at += 1,
        }
    }
    found
}

/// Priority-0 mutants of one line's comparison operators. With `spaced` (the profile's comparison_spaced) only an
/// operator with a space on both sides counts, so `Array<string>` or `x=>1` is never read as a comparison.
pub fn mutants(raw: &Text, masked: &Text, spaced: bool) -> Vec<Edit> {
    let mut out = Vec::new();
    for found in find(&masked.chars) {
        if spaced && !is_space_around(masked, found.start, found.end) {
            continue;
        }
        out.push(Edit {
            priority: 0,
            op: format!("{} -> {}", found.op, found.swap),
            mutated: raw.replaced(found.start, found.end, found.swap),
        });
    }
    out
}

/// Python `masked[start-1:start].isspace() and masked[end:end+1].isspace()`: an empty slice is not a space.
fn is_space_around(masked: &Text, start: usize, end: usize) -> bool {
    let before = start.checked_sub(1).and_then(|i| masked.chars.get(i));
    let after = masked.chars.get(end);
    matches!(before, Some(&c) if py_isspace(c)) && matches!(after, Some(&c) if py_isspace(c))
}
