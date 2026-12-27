//! Which findings of one file a change brings, given the findings of its base version and how its lines map onto that
//! version (static-gate-core `LineMap`). A finding on a line the change added or edited is new. A finding on a line the
//! change left alone is new unless the base version has the same finding on the line it was: the same rule and the same
//! message, a line the message names mapped onto the base too. So a finding the change causes there (an import it left
//! unused, a name it made a redefinition) is new, and one the base already had is not. Each base finding answers for one
//! current finding, so a second copy of an old finding is new. The caller treats every finding of a file the base does
//! not have as new.

use gate_runner_core::report::Finding;
use static_gate_core::gate::LineMap;
use std::collections::BTreeMap;

/// For each of `current` (the findings of the file's current version), whether the change brings it: `base` holds the
/// findings of the base version, `lines` maps the current lines onto it.
#[must_use]
pub fn new_findings(current: &[Finding], base: &[Finding], lines: &LineMap) -> Vec<bool> {
    let mut old: BTreeMap<(String, u64, String), usize> = BTreeMap::new();
    for finding in base {
        if let Some(line) = line_of(finding) {
            *old.entry((finding.rule.clone(), line, finding.message.clone())).or_default() += 1;
        }
    }
    current
        .iter()
        .map(|finding| {
            let Some(base_line) = line_of(finding).and_then(|line| lines.base_line(line)) else {
                return true;
            };
            match old.get_mut(&(finding.rule.clone(), base_line, on_base(&finding.message, lines))) {
                Some(count) if *count > 0 => {
                    *count -= 1;
                    false
                }
                _ => true,
            }
        })
        .collect()
}

fn line_of(finding: &Finding) -> Option<u64> {
    finding.line.and_then(|line| u64::try_from(line).ok())
}

/// The mark a line the message names gets when the change edited that line: no base message holds it.
const CHANGED_LINE: &str = " (changed)";

/// The message as the base version would word it: each `line <n>` it names (ruff's F811 names the line it redefines)
/// becomes the base line that line was; a line the change edited keeps its number with a mark no base message has.
#[must_use]
pub fn on_base(message: &str, lines: &LineMap) -> String {
    const WORD: &str = "line ";
    let mut out = String::new();
    let mut rest = message;
    while let Some(at) = rest.find(WORD) {
        let (before, after) = rest.split_at(at + WORD.len());
        out.push_str(before);
        let digits = after.len() - after.trim_start_matches(|c: char| c.is_ascii_digit()).len();
        let whole_word = !rest[..at].ends_with(|c: char| c.is_alphanumeric() || c == '_');
        if digits > 0 && whole_word {
            let number = &after[..digits];
            if let Some(base) = number.parse::<u64>().ok().and_then(|line| lines.base_line(line)) {
                out.push_str(&base.to_string());
            } else {
                out.push_str(number);
                out.push_str(CHANGED_LINE);
            }
        } else {
            out.push_str(&after[..digits]);
        }
        rest = &after[digits..];
    }
    out.push_str(rest);
    out
}
