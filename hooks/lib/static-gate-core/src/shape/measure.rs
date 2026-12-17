//! Per-function measures (lines, parameters, nesting, CCN) from one source text, with the span check that makes an
//! unmeasurable file a finding.

use super::*;
use super::nesting::nesting;

#[derive(Clone)]
pub(super) struct Measure {
    pub(super) name: String,
    pub(super) start: usize,
    pub(super) end: usize,
    /// Physical lines from the `def`-style line to the last line of the function.
    pub(super) lines: usize,
    /// The parameter count from the syntax tree; None when the grammar gives none (the rule then reports it).
    pub(super) params: Option<usize>,
    pub(super) nesting: usize,
    pub(super) ccn: usize,
}

pub(super) fn measures_file(
    text: &str,
    path: &str,
    language: &str,
    profile: &Value,
) -> Result<(Vec<Measure>, Vec<complexity::ClassInfo>), String> {
    let analysis =
        complexity::analyze_file(text, path, language, profile).map_err(|e| e.to_string());
    measures_with(
        text,
        profile,
        analysis,
        matches!(language, "python" | "go" | "typescript" | "javascript" | "rust"),
    )
}

fn measures_with(
    text: &str,
    profile: &Value,
    analysis: Result<complexity::Analysis, String>,
    physical_rows: bool,
) -> Result<(Vec<Measure>, Vec<complexity::ClassInfo>), String> {
    let analysis = analysis?;
    let masked = complexity::mask(text, profile);
    let lines: Vec<&str> = if physical_rows {
        masked.lines().collect()
    } else {
        complexity::splitlines(&masked)
    };
    let mut functions = Vec::new();
    for f in analysis.functions {
        let start = f.start_line.saturating_sub(1);
        let end = f.end_line.min(lines.len());
        if start >= end || end > lines.len() {
            return Err("invalid function span".into());
        }
        let own: Vec<&str> = f
            .own_lines
            .iter()
            .filter_map(|i| lines.get(*i).copied())
            .collect();
        functions.push(Measure {
            name: f.name,
            start: f.start_line,
            end: f.end_line,
            lines: f.end_line - f.start_line + 1,
            params: f.parameter_count,
            nesting: nesting(&own, profile),
            ccn: f.ccn,
        });
    }
    Ok((functions, analysis.classes))
}
