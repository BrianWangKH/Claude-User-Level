//! The mutants of the given lines of one file (qg_mutate.fileMutants, lines 67-84). The bracket depth before each line
//! is taken over the masked text, as Python does, so a line inside a call or a list is never a delete candidate.

use crate::line::line_mutants;
use crate::mutant::Mutant;
use crate::profile::Profile;
use crate::text::Text;
use static_gate_core::complexity::{bracket_delta, mask, splitlines};

/// Mutants for the 1-based `lines` (ascending) of `text`, a file at `path` of the repo. A line past the end of the
/// file, or line 0, has none.
pub fn file_mutants(path: &str, text: &str, lines: &[usize], profile: &Profile) -> Vec<Mutant> {
    let raw_lines = splitlines(text);
    let masked_all = mask(text, &profile.value);
    let masked_lines = splitlines(&masked_all);
    let depths = depths_before(&masked_lines);
    let mut out = Vec::new();
    for &number in lines {
        if number == 0 || number > raw_lines.len() {
            continue;
        }
        let (Some(raw), Some(masked), Some(&depth)) = (raw_lines.get(number - 1), masked_lines.get(number - 1), depths.get(number - 1)) else {
            continue;
        };
        let raw_text = Text::new(raw);
        let masked_text = Text::new(masked);
        for edit in line_mutants(&raw_text, &masked_text, profile, depth) {
            if edit.mutated != *raw {
                out.push(Mutant {
                    file: path.to_string(),
                    line: number,
                    priority: edit.priority,
                    op: edit.op,
                    original: raw.to_string(),
                    mutated: edit.mutated,
                });
            }
        }
    }
    out
}

/// The bracket depth at the start of each masked line: the running sum of the bracket deltas, never below 0.
fn depths_before(masked_lines: &[&str]) -> Vec<i32> {
    let mut depth = 0;
    let mut depths = Vec::with_capacity(masked_lines.len());
    for line in masked_lines {
        depths.push(depth);
        depth = (depth + bracket_delta(line)).max(0);
    }
    depths
}
