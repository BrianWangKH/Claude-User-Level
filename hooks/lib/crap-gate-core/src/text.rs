//! The Python text helpers moved to coverage-gate-core (re-exported here unchanged), and qg_common.ranges, which only the
//! CRAP judgement uses and stays in this crate.

pub use coverage_gate_core::text::*;

/// qg_common.ranges: sorted numbers as runs, "3-5, 9".
pub fn ranges(numbers: &[usize]) -> String {
    let mut sorted = numbers.to_vec();
    sorted.sort_unstable();
    let mut parts = Vec::new();
    let mut start: Option<usize> = None;
    for (i, &n) in sorted.iter().enumerate() {
        let first = *start.get_or_insert(n);
        if i + 1 == sorted.len() || sorted[i + 1] != n + 1 {
            parts.push(if first == n {
                first.to_string()
            } else {
                format!("{first}-{n}")
            });
            start = None;
        }
    }
    parts.join(", ")
}
