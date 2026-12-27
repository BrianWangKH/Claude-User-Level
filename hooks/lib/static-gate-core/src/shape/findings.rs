//! Shape findings: the changed-line ratchet over functions (lines, parameters, nesting where the profile's `own_rules`
//! lists them; CCN for every language) and classes (WMC), and the unused-import rule where `own_rules` lists it.

use super::*;
use crate::imports;

/// The per-function rules the lint gate's own check runs where a profile lists them in `own_rules`: the rule name,
/// its label, its limit key and its advice.
const FUNCTION_RULES: [(&str, &str, &str, &str); 3] = [
    ("function_lines", "function lines", "function_lines_max", "split it"),
    ("params", "parameters", "params_max", "split it"),
    ("nesting", "nesting depth", "nesting_max", "split it"),
];

/// Every name a profile's `own_rules` may hold.
const OWN_RULE_NAMES: [&str; 4] = ["function_lines", "params", "nesting", "unused_import"];

pub(super) struct MetricRule<'a> {
    id: &'a str,
    label: &'a str,
    limit: usize,
    noun: &'a str,
    advice: &'a str,
}
pub(super) fn rule_finding(
    rule: &MetricRule<'_>,
    value: usize,
    was: Option<usize>,
    name: &str,
    path: &str,
    line: usize,
) -> Option<Finding> {
    let where_ = format!("{name} ({path}:{line})");
    let text = if was.is_some_and(|old| old > rule.limit) {
        let old = was.unwrap();
        if value <= old {
            return None;
        }
        format!(
            "{where_}: {} {value}, was {old} on the base; an over-limit {} must not grow",
            rule.label, rule.noun
        )
    } else if value > rule.limit {
        format!(
            "{where_}: {} {value} > {}; {}",
            rule.label, rule.limit, rule.advice
        )
    } else {
        return None;
    };
    Some(Finding::in_file(rule.id, path, Some(line), text))
}

/// One function as the CCN rule measured it (the same values the rule compared).
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct FunctionFact {
    pub name: String,
    pub start_line: usize,
    pub end_line: usize,
    pub ccn: usize,
}

/// One file's analysis: its findings, its WMC (None on a measure error), and the functions the CCN rule read
/// now and on the base (empty on a measure error, or on the base when the base cannot be measured).
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct FileAnalysis {
    pub findings: Vec<Finding>,
    pub wmc: Option<usize>,
    pub class_wmc: Option<BTreeMap<String, usize>>,
    pub functions_now: Vec<FunctionFact>,
    pub functions_base: Vec<FunctionFact>,
}

/// Production file evaluation. Python, Go, TypeScript and Rust use the shared syntax parser;
/// other language profiles retain their generic analyzer.
pub fn analyse_file_for_language(
    path: &str,
    language: &str,
    text: &str,
    base: Option<&str>,
    changed: &BTreeSet<usize>,
    profile: &Value,
    limits: &ShapeLimits,
) -> FileAnalysis {
    file_analysis_impl(path, language, text, base, changed, profile, limits)
}

#[must_use]
fn fact(m: &Measure) -> FunctionFact {
    FunctionFact {
        name: m.name.clone(),
        start_line: m.start,
        end_line: m.end,
        ccn: m.ccn,
    }
}

/// The rule names a profile's `own_rules` lists. Absent means none; an unknown name is an error (fail closed).
fn own_rules(profile: &Value) -> Result<Vec<&str>, String> {
    let Some(value) = profile.get("own_rules") else {
        return Ok(Vec::new());
    };
    let names = value
        .as_array()
        .ok_or_else(|| "own_rules must be a list of rule names".to_string())?;
    names
        .iter()
        .map(|name| {
            let name = name
                .as_str()
                .ok_or_else(|| "own_rules holds a value that is not a name".to_string())?;
            if OWN_RULE_NAMES.contains(&name) {
                Ok(name)
            } else {
                Err(format!("unknown own rule {name}"))
            }
        })
        .collect()
}

/// The value one per-function rule compares: None when the grammar gives no parameter count.
fn function_value(m: &Measure, rule: &str) -> Option<usize> {
    match rule {
        "function_lines" => Some(m.lines),
        "params" => m.params,
        _ => Some(m.nesting),
    }
}

fn measure_error(path: &str, e: &str) -> FileAnalysis {
    FileAnalysis {
        findings: vec![Finding::in_file(
            "measure",
            path,
            None,
            format!(
                "{path}: can't measure ({})",
                e.chars().take(200).collect::<String>()
            ),
        )],
        ..FileAnalysis::default()
    }
}

/// The findings of the per-function rules the profile lists, for the functions that hold a changed line, and of CCN.
fn function_findings(
    path: &str,
    own: &[&str],
    current: &[Measure],
    old: &[Measure],
    changed: &BTreeSet<usize>,
    limits: &ShapeLimits,
) -> Vec<Finding> {
    let old_by_name: BTreeMap<&str, &Measure> = old.iter().map(|m| (m.name.as_str(), m)).collect();
    let mut findings = Vec::new();
    let ccn = MetricRule {
        id: "ccn",
        label: "CCN",
        limit: limits["ccn_max"],
        noun: "function",
        advice: "split it",
    };
    for f in current {
        if !changed.iter().any(|n| f.start <= *n && *n <= f.end) {
            continue;
        }
        let was = old_by_name.get(f.name.as_str()).copied();
        for (rule, label, key, advice) in FUNCTION_RULES {
            if !own.contains(&rule) {
                continue;
            }
            let Some(value) = function_value(f, rule) else {
                findings.push(Finding::in_file(
                    "measure",
                    path,
                    Some(f.start),
                    format!("{} ({path}:{}): can't count the parameters", f.name, f.start),
                ));
                continue;
            };
            let rule_def = MetricRule {
                id: rule,
                label,
                limit: limits[key],
                noun: "function",
                advice,
            };
            let prior = was.and_then(|m| function_value(m, rule));
            if let Some(found) = rule_finding(&rule_def, value, prior, &f.name, path, f.start) {
                findings.push(found);
            }
        }
        let was_ccn = was.map(|m| m.ccn);
        if let Some(found) = rule_finding(&ccn, f.ccn, was_ccn, &f.name, path, f.start) {
            findings.push(found);
        }
    }
    findings
}

/// The WMC findings of the classes that hold a changed line.
fn class_findings(
    path: &str,
    classes: &[complexity::ClassInfo],
    old_classes: &[complexity::ClassInfo],
    changed: &BTreeSet<usize>,
    limits: &ShapeLimits,
) -> Vec<Finding> {
    let old_class: BTreeMap<&str, &complexity::ClassInfo> =
        old_classes.iter().map(|c| (c.name.as_str(), c)).collect();
    let rule = MetricRule {
        id: "wmc",
        label: "WMC",
        limit: limits["wmc_max"],
        noun: "class",
        advice: "split the class",
    };
    classes
        .iter()
        .filter(|c| changed.iter().any(|n| c.start_line <= *n && *n <= c.end_line))
        .filter_map(|c| {
            rule_finding(
                &rule,
                c.wmc,
                old_class.get(c.name.as_str()).map(|x| x.wmc),
                &c.name,
                path,
                c.start_line,
            )
        })
        .collect()
}

fn file_analysis_impl(
    path: &str,
    language: &str,
    text: &str,
    base: Option<&str>,
    changed: &BTreeSet<usize>,
    profile: &Value,
    limits: &ShapeLimits,
) -> FileAnalysis {
    let own = match own_rules(profile) {
        Ok(own) => own,
        Err(e) => {
            return FileAnalysis {
                findings: vec![Finding::in_file("measure", path, None, format!("{path}: can't read own_rules ({e})"))],
                ..FileAnalysis::default()
            }
        }
    };
    let measure = |s: &str| measures_file(s, path, language, profile);
    let (current, classes) = match measure(text) {
        Ok(v) => v,
        Err(e) => return measure_error(path, &e),
    };
    let (old, old_classes) = base.and_then(|s| measure(s).ok()).unwrap_or_default();
    let mut findings = Vec::new();
    if own.contains(&"unused_import") {
        match imports::file_findings(path, text, changed, profile) {
            Ok(found) => findings.extend(found),
            Err(e) => findings.push(Finding::in_file(
                "measure",
                path,
                None,
                format!(
                    "{path}: can't check imports ({})",
                    e.chars().take(200).collect::<String>()
                ),
            )),
        }
    }
    findings.extend(function_findings(path, &own, &current, &old, changed, limits));
    findings.extend(class_findings(path, &classes, &old_classes, changed, limits));
    FileAnalysis {
        findings,
        wmc: Some(current.iter().map(|m| m.ccn).sum()),
        class_wmc: Some(classes.iter().map(|c| (c.name.clone(), c.wmc)).collect()),
        functions_now: current.iter().map(fact).collect(),
        functions_base: old.iter().map(fact).collect(),
    }
}
