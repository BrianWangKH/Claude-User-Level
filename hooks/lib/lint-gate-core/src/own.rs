//! The own rules, as a lint report: CCN, WMC, the duplicate rule, its exclusion markers, and the per-language rules each
//! profile's `own_rules` lists (function lines, parameters, nesting, unused imports, for the languages no native linter
//! covers). The rules and the changed-file selection are static-gate-core's, so the findings and the facts file come
//! from that library. A finding names its file and line; one about the whole change (the count of new markers) has an
//! empty path. Pass with no finding, block with findings, error when the run can't finish (fail closed).

use gate_runner_core::report::{Finding, Report, Status};
use static_gate_core::gate::{self, Host};
use std::path::PathBuf;

const GATE: &str = "own";

/// Runs the own rules over the checkout at `repo`, and writes the facts file at `facts` when one is given. `home` is the
/// Claude home root (the rules read its quality limits and language profiles from it).
pub fn run(repo: &str, facts: Option<&str>, home: fn() -> Result<PathBuf, String>) -> Report {
    gate::install(Host { home });
    match gate::check_rules(repo, facts) {
        Ok(found) => {
            let status = if found.is_empty() { Status::Pass } else { Status::Block };
            let findings = found
                .into_iter()
                .map(|f| Finding {
                    tool: GATE.into(),
                    rule: f.rule,
                    path: f.path,
                    line: f.line.and_then(|line| i64::try_from(line).ok()),
                    message: f.text,
                })
                .collect();
            Report {
                gate: GATE.into(),
                status,
                findings,
                problems: Vec::new(),
                notes: Vec::new(),
            }
        }
        Err(problem) => Report::error(GATE, problem),
    }
}
