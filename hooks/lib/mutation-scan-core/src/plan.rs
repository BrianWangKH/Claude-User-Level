//! The plan: candidate lines, their mutants and the selection. A candidate is a
//! changed line that the coverage run executed (hits > 0) and that no exclusion marker covers (the facts' marked
//! lines). A file the repo's guard file names (the facts' guarded mark) has none. A changed file whose language has no
//! syntax profile refuses the whole plan before the baseline runs.
//! A file with no coverage entry gives no mutants and no note. An unreadable input or a bad profile is an error:
//! nothing is returned for it, so the caller writes nothing.

use crate::coverage;
use crate::facts;
use crate::file::file_mutants;
use crate::input::repo_text;
use crate::mutant::Mutant;
use crate::profile::Profile;
use crate::select::select;
use serde_json::{json, Map, Value};
use std::fs;
use std::path::Path;

/// Everything the plan reads: the repo, the two input files, the home's profiles and the mutant cap.
pub struct Inputs<'a> {
    pub repo: &'a Path,
    pub facts: &'a Path,
    pub coverage: &'a Path,
    pub profiles: &'a Map<String, Value>,
    pub mutation_max: usize,
}

/// lines: the candidate lines; candidates: every mutant of them; selected: the
/// mutants returned.
pub struct Counts {
    pub lines: usize,
    pub candidates: usize,
    pub selected: usize,
}

pub struct Plan {
    pub mutants: Vec<Mutant>,
    pub counts: Counts,
    /// Always empty: every case that was a note (no coverage entry, no profile) now follows Python, which is silent
    /// for the first and an error for the second. Kept so the --out document keeps its shape.
    pub notes: Vec<String>,
}

pub fn plan(inputs: &Inputs) -> Result<Plan, String> {
    let facts = facts::read(inputs.facts)?;
    let coverage = coverage::read(inputs.coverage)?;
    // Every changed file's profile is looked up before any file is mutated, as fullScan does per language.
    let mut profiles = Vec::with_capacity(facts.len());
    for file in &facts {
        let value = inputs.profiles.get(&file.language).ok_or_else(|| no_profile(&file.language))?;
        profiles.push(value);
    }
    let mut all = Vec::new();
    let mut lines_total = 0;
    for (file, value) in facts.iter().zip(profiles).filter(|(file, _)| !file.guarded) {
        let Some(hits) = coverage.get(&file.path) else {
            continue;
        };
        let profile = Profile::from_value(value).map_err(|p| format!("languages.{}: {p}", file.language))?;
        let lines: Vec<usize> = file
            .changed_lines
            .iter()
            .copied()
            .filter(|n| hits.get(n).is_some_and(|h| *h > 0.0) && !file.marked_lines.contains(n))
            .collect();
        lines_total += lines.len();
        if lines.is_empty() {
            continue;
        }
        let text = repo_text(inputs.repo, &file.path)?;
        all.extend(file_mutants(&file.path, &text, &lines, &profile));
    }
    let candidates = all.len();
    let selected = select(all, inputs.mutation_max);
    let counts = Counts {
        lines: lines_total,
        candidates,
        selected: selected.len(),
    };
    Ok(Plan {
        mutants: selected,
        counts,
        notes: Vec::new(),
    })
}

/// The ConfigError text of qg_common.syntaxProfile, with the two ways out.
fn no_profile(language: &str) -> String {
    format!(
        "no syntax profile for language '{language}' in hooks/lib/qg_langs.json: add one there, or turn the language off \
         with \"languages\": {{\"{language}\": false}} in .claude/quality-gates.json"
    )
}

/// The `--out` document: the selected mutants, the counts and the notes.
pub fn to_json(plan: &Plan) -> Value {
    json!({
        "mutants": plan.mutants.iter().map(Mutant::to_json).collect::<Vec<Value>>(),
        "counts": {
            "lines": plan.counts.lines,
            "candidates": plan.counts.candidates,
            "selected": plan.counts.selected,
        },
        "notes": plan.notes,
    })
}

/// Writes the plan document to `out`. Called only after a successful plan.
pub fn write_out(plan: &Plan, out: &Path) -> Result<(), String> {
    fs::write(out, format!("{}\n", to_json(plan)))
        .map_err(|e| format!("{}: can't be written ({e})", out.display()))
}
