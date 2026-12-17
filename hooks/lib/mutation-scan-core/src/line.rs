//! The mutants of one line (qg_mutate.lineMutants, lines 38-64), in Python's order: comparisons, bool_swap,
//! negation, delete, literals, arithmetic. The operators are found on the masked line (comments and string contents
//! blanked), and each edit is applied to the raw line at the same character span.

use crate::compare;
use crate::mutant::Edit;
use crate::profile::{Profile, Rewrite};
use crate::text::Text;
use static_gate_core::complexity::{bracket_delta, py_isspace};

/// Every mutation of one line. `depth_before` is the bracket depth at the start of the line (qg_mutate.fileMutants).
pub fn line_mutants(raw: &Text, masked: &Text, profile: &Profile, depth_before: i32) -> Vec<Edit> {
    let mut out = compare::mutants(raw, masked, profile.comparison_spaced);
    rewrite_all(&profile.bool_swaps, raw, masked, &mut out);
    if let Some(negation) = &profile.negation {
        for (start, end) in negation.find_all(masked) {
            out.push(Edit {
                priority: 1,
                op: format!("drop {}", py_strip(&masked.slice(start, end))),
                mutated: raw.replaced(start, end, ""),
            });
        }
    }
    out.extend(delete_statement(&raw.string, &masked.string, profile, depth_before));
    rewrite_all(&profile.literal_swaps, raw, masked, &mut out);
    rewrite_all(&profile.arithmetic, raw, masked, &mut out);
    out
}

fn rewrite_all(rules: &[Rewrite], raw: &Text, masked: &Text, out: &mut Vec<Edit>) {
    for rule in rules {
        for (start, end) in rule.pattern.find_all(masked) {
            out.push(Edit {
                priority: rule.priority,
                op: rule.label.clone(),
                mutated: raw.replaced(start, end, &rule.new),
            });
        }
    }
}

/// The delete mutant of a simple statement: the line, with its indentation kept, becomes the profile's delete_with
/// (qg_mutate.lineMutants' delete rule). Not for a block header, a closing bracket, a line that continues, or a line
/// inside a bracket.
fn delete_statement(raw: &str, masked: &str, profile: &Profile, depth_before: i32) -> Option<Edit> {
    let stripped = py_strip(masked);
    if stripped.is_empty() || depth_before != 0 || bracket_delta(masked) != 0 {
        return None;
    }
    if stripped.ends_with(profile.block_open.as_str())
        || profile.no_delete_start.is_match(stripped)
        || stripped.ends_with(['\\', ',', '('])
    {
        return None;
    }
    let replacement = profile.delete_with.as_str();
    if py_strip(raw) == replacement {
        return None;
    }
    let indent = &raw[..raw.len() - raw.trim_start_matches(py_isspace).len()];
    Some(Edit {
        priority: 2,
        op: "delete statement".to_string(),
        mutated: format!("{indent}{replacement}"),
    })
}

/// Python str.strip() (whitespace as str.isspace).
pub fn py_strip(text: &str) -> &str {
    text.trim_matches(py_isspace)
}
