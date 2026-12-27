//! Pure orchestration and shared result types for the static gate rules.
//!
//! File access and corpus discovery belong to the caller. Ordered maps and vectors
//! make output stable across runs and keep the rule engine independent of Git.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::Value;

use crate::{dup, shape};

/// One finding. `path` is the changed file it is about, relative to the checkout, so a caller can tell whose file it is;
/// empty only for a finding about the whole change. `line` is 1-based, None when the finding is about the whole file.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Finding {
    pub rule: String,
    pub path: String,
    pub line: Option<usize>,
    pub text: String,
}

impl Finding {
    pub fn in_file(
        rule: impl Into<String>,
        path: impl Into<String>,
        line: Option<usize>,
        text: impl Into<String>,
    ) -> Self {
        Self {
            rule: rule.into(),
            path: path.into(),
            line,
            text: text.into(),
        }
    }

    pub fn of_change(rule: impl Into<String>, text: impl Into<String>) -> Self {
        Self::in_file(rule, "", None, text)
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct CorpusFile {
    pub path: String,
    pub text: String,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ChangedFile {
    pub language: String,
    pub path: String,
    pub lines: BTreeSet<usize>,
}

/// What the check analysed in one changed file: its changed lines and the functions the CCN rule read now and on
/// the base, the lines its exclusion markers cover, and whether the repo's guard file names it as test code (the last
/// two filled by the caller for `--facts` only; empty and false until then). Written by `--facts`.
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct FileFacts {
    pub path: String,
    pub language: String,
    pub changed_lines: BTreeSet<usize>,
    pub marked_lines: BTreeSet<usize>,
    pub markers: Vec<crate::markers::MarkerOccurrence>,
    pub guarded: bool,
    pub functions_now: Vec<shape::FunctionFact>,
    pub functions_base: Vec<shape::FunctionFact>,
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct StaticFindings {
    pub findings: Vec<Finding>,
    pub wmc: BTreeMap<String, usize>,
    pub class_wmc: BTreeMap<String, BTreeMap<String, usize>>,
    pub files: Vec<FileFacts>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum RuleError {
    Deadline,
    InvalidConfig(String),
    Read(String),
}

impl std::fmt::Display for RuleError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Deadline => f.write_str("static analysis deadline reached"),
            Self::InvalidConfig(message) => f.write_str(message),
            Self::Read(message) => f.write_str(message),
        }
    }
}

impl std::error::Error for RuleError {}

/// Inputs already discovered/read by the adapter. `changed` line numbers are 1-based.
pub struct RuleContext<'a> {
    pub changes: &'a BTreeMap<String, BTreeMap<String, BTreeSet<usize>>>,
    /// Caller order from the diff parser; used for every externally visible rule ordering.
    pub change_order: &'a [ChangedFile],
    pub texts: &'a BTreeMap<String, String>,
    pub langs: &'a Value,
    pub limits: &'a Value,
    pub base_texts: &'a BTreeMap<String, Option<String>>,
    pub language_limits: Option<&'a Value>,
    pub language_notes: Option<&'a Value>,
}

/// Evaluate per-file function and class shape rules. Completed files are retained
/// if a later tick reports a deadline.
pub fn evaluate_shapes(
    context: &RuleContext<'_>,
    result: &mut StaticFindings,
    tick: &mut dyn FnMut() -> Result<(), RuleError>,
) -> Result<(), RuleError> {
    evaluate_shapes_with_reader(
        context,
        result,
        &mut |path| {
            context
                .texts
                .get(path)
                .cloned()
                .ok_or_else(|| format!("missing changed text for {path}"))
        },
        &mut |path| Ok(context.base_texts.get(path).cloned().flatten()),
        tick,
    )
}

/// Reader-based shape evaluation keeps current/base reads ordered after each deadline check.
pub fn evaluate_shapes_with_reader(
    context: &RuleContext<'_>,
    result: &mut StaticFindings,
    read_text: &mut dyn FnMut(&str) -> Result<String, String>,
    read_base: &mut dyn FnMut(&str) -> Result<Option<String>, String>,
    tick: &mut dyn FnMut() -> Result<(), RuleError>,
) -> Result<(), RuleError> {
    for changed in context.change_order {
        let language = &changed.language;
        let path = &changed.path;
        let profile = context.langs.get(language).ok_or_else(|| {
            RuleError::InvalidConfig(format!("missing language profile: {language}"))
        })?;
        tick()?;
        let text = read_text(path).map_err(RuleError::Read)?;
        let base = read_base(path).unwrap_or(None);
        let override_limits = context.language_limits.and_then(|v| v.get(language));
        let limits = shape::limits_for_override(context.limits, override_limits)?;
        let analysis = shape::analyse_file_for_language(
            path,
            language,
            &text,
            base.as_deref(),
            &changed.lines,
            profile,
            &limits,
        );
        let note = context
            .language_notes
            .and_then(|v| v.get(language))
            .and_then(Value::as_str)
            .unwrap_or("");
        result.findings.extend(analysis.findings.into_iter().map(|mut f| {
            if f.rule == "ccn" {
                f.text.push_str(note)
            }
            f
        }));
        if let Some(wmc) = analysis.wmc {
            result.wmc.insert(path.clone(), wmc);
        }
        if let Some(class_wmc) = analysis.class_wmc {
            result.class_wmc.insert(path.clone(), class_wmc);
        }
        result.files.push(FileFacts {
            path: path.clone(),
            language: language.clone(),
            changed_lines: changed.lines.clone(),
            marked_lines: BTreeSet::new(),
            markers: Vec::new(),
            guarded: false,
            functions_now: analysis.functions_now,
            functions_base: analysis.functions_base,
        });
    }
    Ok(())
}

/// Run the duplicate rule as its own transaction: a deadline/error discards all
/// findings accumulated by this invocation, while prior shape results remain.
pub fn evaluate_duplicates(
    context: &RuleContext<'_>,
    corpus: &BTreeMap<String, Vec<CorpusFile>>,
    tick: &mut dyn FnMut() -> Result<(), RuleError>,
) -> Result<Vec<Finding>, RuleError> {
    dup::findings(context, corpus, tick)
}
