//! The one stdout object of the CLI: {"gate", "status", "reason", "problems"}.

use crate::outcome::Outcome;
use crate::reuse;
use crate::scan::Judged;
use serde_json::{json, Value};

pub const GATE: &str = "mutation-plan";

pub fn pass(reason: &str) -> Value {
    json!({"gate": GATE, "status": "pass", "reason": reason, "problems": []})
}

pub fn error(problem: &str) -> Value {
    json!({"gate": GATE, "status": "error", "reason": "", "problems": [problem]})
}

/// The gate of `run`'s report.
pub const RUN_GATE: &str = "mutation-run";

/// The verdict of `run` and its exit code: 0 pass (no survivor), 1 block (survivors), 2 error (never a pass), 3 skipped.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Pass,
    Block,
    Error,
    Skipped,
}

impl Verdict {
    pub fn exit_code(self) -> u8 {
        match self {
            Verdict::Pass => 0,
            Verdict::Block => 1,
            Verdict::Error => 2,
            Verdict::Skipped => 3,
        }
    }

    fn name(self) -> &'static str {
        match self {
            Verdict::Pass => "pass",
            Verdict::Block => "block",
            Verdict::Error => "error",
            Verdict::Skipped => "skipped",
        }
    }
}

/// The one stdout object of `run`: {"gate", "status", "reason", "problems", "results", "counts", "survivors"}. `results`
/// is every judged mutant in plan order (`id` is its index in the plan's list, `kind` its op); `counts` tallies the
/// outcomes; `survivors` repeats the results whose outcome is survived. A skipped or errored run has no results.
pub fn run_document(verdict: Verdict, reason: &str, problems: &[String], judged: &[Judged]) -> Value {
    run_document_with(verdict, reason, problems, judged, &[])
}

/// `run_document` with the notes of the selections that fell back to the whole command (`select_fallback`). Each result
/// also carries `original`, `replacement` and `sha256`, the key a later run reuses it by (`run --previous`), `reused`,
/// and `tests` ("whole", "selected", "related"; null when reused), and `test_files` (the test files that ran for it, each
/// {file, sha256}: a caught result is reused only while they are all unchanged). A survived result is never reused: it
/// runs again. `reused` counts the reused results.
pub fn run_document_with(verdict: Verdict, reason: &str, problems: &[String], judged: &[Judged], fallbacks: &[String]) -> Value {
    let items: Vec<Value> = judged.iter().map(item).collect();
    let survivors: Vec<Value> = judged.iter().filter(|j| j.outcome == Outcome::Survived).map(item).collect();
    let tally = |wanted: Outcome| judged.iter().filter(|j| j.outcome == wanted).count();
    json!({
        "gate": RUN_GATE,
        "status": verdict.name(),
        "reason": reason,
        "problems": problems,
        "results": items,
        "counts": {
            "caught": tally(Outcome::Caught),
            "survived": tally(Outcome::Survived),
            "invalid": tally(Outcome::Invalid),
            "timeout": tally(Outcome::Timeout),
        },
        "survivors": survivors,
        "reused": judged.iter().filter(|j| j.reused).count(),
        "select_fallback": fallbacks,
    })
}

fn item(judged: &Judged) -> Value {
    json!({
        "id": judged.id,
        "file": judged.mutant.file,
        "line": judged.mutant.line,
        "kind": judged.mutant.op,
        "outcome": judged.outcome.name(),
        "original": judged.mutant.original,
        "replacement": judged.mutant.mutated,
        "sha256": judged.sha256,
        "reused": judged.reused,
        "tests": judged.tests,
        "test_files": reuse::test_files_json(&judged.test_files),
    })
}
