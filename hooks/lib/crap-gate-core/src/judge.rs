//! Rules 2, 3 and 5 of the CRAP gate for one changed file. CCN comes from static-gate-core's analyze, the one engine both gates use.

use crate::coverage::LineHits;
use crate::text::ranges;
use serde_json::Value;
use static_gate_core::complexity::{analyze_file, ComplexityError, FunctionInfo};
use std::collections::{BTreeSet, HashMap};

/// The limits the judgement reads (config values, passed in by the caller).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub ccn_max: i64,
    pub crap_max: i64,
}

/// The functions of a source text under a language profile, as analyze finds them.
pub fn functions(
    source: &str,
    path: &str,
    language: &str,
    profile: &Value,
) -> Result<Vec<FunctionInfo>, ComplexityError> {
    Ok(analyze_file(source, path, language, profile)?.functions)
}

/// The functions CRAP judges (judgedFunctions): one a changed line touches, and not one already over ccn_max on the
/// base under the same name (its growth is the lint-gate own check's). For a name the base holds more than once, the last one
/// counts, as the Python dict did.
pub fn judged_functions<'a>(
    changed: &BTreeSet<usize>,
    now: &'a [FunctionInfo],
    base: &[FunctionInfo],
    ccn_max: i64,
) -> Vec<&'a FunctionInfo> {
    let base_ccn: HashMap<&str, usize> = base.iter().map(|f| (f.name.as_str(), f.ccn)).collect();
    now.iter()
        .filter(|f| {
            f.start_line <= f.end_line && changed.range(f.start_line..=f.end_line).next().is_some()
        })
        .filter(|f| {
            !base_ccn
                .get(f.name.as_str())
                .is_some_and(|&ccn| ccn as i128 > i128::from(ccn_max))
        })
        .collect()
}

/// CRAP = ccn^2 * (1 - cov)^3 + ccn (the formula of the gate; the power is libm's pow, as Python's float ** int).
pub fn crap_value(ccn: usize, cov: f64) -> f64 {
    let c = ccn as f64;
    c * c * (1.0 - cov).powf(3.0) + c
}

/// Where a changed file stands in the coverage report.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FileCover<'a> {
    /// No coverage report at all: no rule applies to the file (Python cover is None).
    NoReport,
    /// A report exists but holds no entry for the file (also an empty report).
    NotInReport,
    /// The file's hits per line.
    Lines(&'a LineHits),
}

/// How the caller's coverage targets were derived, and the text of the message for a file the report leaves out.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CoverHint<'a> {
    /// Whether the language's coverage targets come from the diff (qg_common.derivesTargets).
    pub derives_targets: bool,
    /// The gate's config file, as the message names it (qg_common.CONFIG_FILE).
    pub config_file: &'a str,
    /// qg_common.commandHint for the coverage key, computed by the caller.
    pub command_hint: &'a str,
}

/// One changed file: its changed lines, its functions now and on the base, its coverage and its exclusion-marked lines.
#[derive(Clone, Copy, Debug)]
pub struct FileInput<'a> {
    pub path: &'a str,
    pub changed: &'a BTreeSet<usize>,
    pub now: &'a [FunctionInfo],
    pub base: &'a [FunctionInfo],
    pub cover: FileCover<'a>,
    pub marked: &'a BTreeSet<usize>,
}

/// The findings of one changed file, in the order evaluate appends them: CRAP over crap_max (rule 2), then the changed
/// lines no test runs (rule 3), or the file the report leaves out (rule 5).
pub fn file_findings(input: &FileInput, limits: &Limits, hint: &CoverHint) -> Vec<String> {
    match input.cover {
        FileCover::NoReport => Vec::new(),
        FileCover::NotInReport if hint.derives_targets => {
            vec![unmeasured_finding(input.path, hint)]
        }
        FileCover::NotInReport => Vec::new(),
        FileCover::Lines(cover) => {
            let judged = judged_functions(input.changed, input.now, input.base, limits.ccn_max);
            let mut out = crap_findings(input.path, &judged, cover, input.marked, limits.crap_max);
            let missed: Vec<usize> = input
                .changed
                .iter()
                .copied()
                .filter(|n| cover.get(n) == Some(&0) && !input.marked.contains(n))
                .collect();
            if !missed.is_empty() {
                out.push(format!(
                    "{}:{}: changed, never executed by a test; delete, or mark with a reason",
                    input.path,
                    ranges(&missed)
                ));
            }
            out
        }
    }
}

/// Rule 2: each judged function whose CRAP is over crap_max, from its CCN and the executed share of its executable
/// lines (executable = in the report and not marked; a function with none is not judged).
fn crap_findings(
    path: &str,
    functions: &[&FunctionInfo],
    cover: &LineHits,
    marked: &BTreeSet<usize>,
    crap_max: i64,
) -> Vec<String> {
    let mut out = Vec::new();
    for f in functions {
        let executable: Vec<usize> = (f.start_line..=f.end_line)
            .filter(|n| cover.contains_key(n) && !marked.contains(n))
            .collect();
        if executable.is_empty() {
            continue;
        }
        let executed = executable.iter().filter(|&&n| cover[&n] > 0).count();
        let cov = executed as f64 / executable.len() as f64;
        let crap = crap_value(f.ccn, cov);
        if crap > crap_max as f64 {
            out.push(format!(
                "{} ({}:{}): CRAP {:.0} > {} (CCN {}, coverage {:.0}%); split it or delete untested branches",
                f.name,
                path,
                f.start_line,
                crap,
                crap_max,
                f.ccn,
                cov * 100.0
            ));
        }
    }
    out
}

/// Rule 5 (qg_common.derivesTargets case of evaluate's unmeasured): a changed file the derived-target report left out
/// counts as not covered, never as passing.
fn unmeasured_finding(path: &str, hint: &CoverHint) -> String {
    format!(
        "{path}: changed, but the coverage run reported nothing for it, so none of its lines count as covered; \
         check the coverage config's omit and skip_empty, or add the path to \"exclude\" in {}; {}",
        hint.config_file, hint.command_hint
    )
}
