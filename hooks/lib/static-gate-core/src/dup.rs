//! Changed-line duplicate-block detection over a caller-provided ordered corpus.

use crate::{
    complexity, markers,
    static_rules::{CorpusFile, Finding, RuleContext, RuleError},
};
use regex::Regex;
use serde_json::Value;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::OnceLock;

pub const MARKER_TAG: &str = "dup-ok:";
#[derive(Clone, Debug)]
struct Place {
    path: String,
    first: usize,
    last: usize,
}
#[derive(Clone, Debug)]
struct Kept {
    number: usize,
    line: String,
}
fn re(p: &str) -> Result<Regex, String> {
    Regex::new(p).map_err(|e| e.to_string())
}
fn normalize(text: &str, profile: &Value) -> Vec<Kept> {
    let masked = complexity::mask(text, profile);
    complexity::splitlines(&masked)
        .into_iter()
        .enumerate()
        .filter_map(|(i, l)| {
            let s = l.split_whitespace().collect::<Vec<_>>().join(" ");
            (!s.is_empty()).then_some(Kept {
                number: i + 1,
                line: s,
            })
        })
        .collect()
}
fn has_name(line: &str, literals: &HashSet<String>) -> bool {
    static IDENTIFIER: OnceLock<Regex> = OnceLock::new();
    let re =
        IDENTIFIER.get_or_init(|| Regex::new(r"[A-Za-z_]\w*").expect("constant identifier regex"));
    re.find_iter(line).any(|m| !literals.contains(m.as_str()))
}
fn import_numbers(text: &str, profile: &Value, start: Option<&Regex>) -> HashSet<usize> {
    let Some(start) = start else {
        return HashSet::new();
    };
    let masked = complexity::mask(text, profile);
    // qg_imports.statementExtents splits the masked text on "\n" alone (a \r stays in its line).
    let lines: Vec<&str> = masked.split('\n').collect();
    let mut out = HashSet::new();
    let mut i = 0;
    while i < lines.len() {
        if start.is_match(lines[i]) {
            let first = i;
            let mut depth = 0i32;
            while i < lines.len() {
                for c in lines[i].chars() {
                    if matches!(c, '(' | '[' | '{') {
                        depth += 1
                    } else if ")]}".contains(c) {
                        depth -= 1
                    }
                }
                if (depth <= 0 && !lines[i].trim_end().ends_with('\\')) || i + 1 == lines.len() {
                    break;
                }
                i += 1;
            }
            for n in first..=i {
                out.insert(n + 1);
            }
            i += 1
        } else {
            i += 1
        }
    }
    out
}
fn base_lines(text: &str, profile: &Value, import_line: Option<&Regex>) -> Vec<Kept> {
    let imports = import_numbers(text, profile, import_line);
    let literals: HashSet<String> = profile
        .get("literals")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_array)
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect();
    normalize(text, profile)
        .into_iter()
        .filter(|l| has_name(&l.line, &literals) && !imports.contains(&l.number))
        .collect()
}
/// The `nolint_ban` switch of home.json quality: absent means off (no shipped config omits it), a value must be a bool.
fn nolint_ban_on(limits: &Value) -> Result<bool, RuleError> {
    match limits.get("nolint_ban") {
        None => Ok(false),
        Some(value) => value
            .as_bool()
            .ok_or_else(|| RuleError::InvalidConfig("invalid limit nolint_ban".into())),
    }
}
fn ceil_pct(pct: usize, n: usize) -> usize {
    (pct * n).div_ceil(100)
}
fn marker_list(text: &str, profile: &Value) -> Vec<(usize, bool, bool)> {
    let Some(comment) = profile.get("line_comment").and_then(Value::as_str) else {
        return Vec::new();
    };
    let masked = complexity::mask(text, profile);
    let marker_profile = {
        let mut p = profile.clone();
        if let Some(o) = p.as_object_mut() {
            o.insert("line_comment".into(), Value::Null);
            o.insert("block_comment".into(), Value::Null);
        }
        p
    };
    let code = complexity::mask(text, &marker_profile);
    let tag = re(&format!(
        r"{}\s*{}",
        regex::escape(comment),
        regex::escape(MARKER_TAG)
    ))
    .ok();
    let (Some(tag), raw) = (tag, complexity::splitlines(text)) else {
        return Vec::new();
    };
    let _ = masked;
    complexity::splitlines(&code)
        .into_iter()
        .enumerate()
        .filter_map(|(i, l)| {
            tag.find(l).map(|m| {
                let valid = raw
                    .get(i)
                    .and_then(|line| line.get(m.end()..))
                    .is_some_and(|s| re(r"\w").ok().is_some_and(|r| r.is_match(s)));
                (i + 1, valid, !l[..m.start()].trim().is_empty())
            })
        })
        .collect()
}
fn marker_releases(
    mark: (usize, bool, bool),
    first: usize,
    last: usize,
    numbers: &[usize],
) -> bool {
    let (line, valid, trailing) = mark;
    if !valid {
        return false;
    }
    if trailing {
        return first <= line && line <= last;
    }
    let (low, high) = if line < first {
        (line, first)
    } else {
        (first, line)
    };
    line <= last && !numbers.iter().any(|n| low < *n && *n < high)
}
fn finding(run: &Run, profile: &Value) -> Finding {
    let mut text = format!(
        "{}:{}: {} lines repeat {}:{} — extract a shared function",
        run.path, run.first, run.count, run.other.0, run.other.1
    );
    if let Some(c) = profile.get("line_comment").and_then(Value::as_str) {
        text.push_str(&format!(
            ", or mark an intended copy with \"{c} {MARKER_TAG} <reason>\""
        ));
    }
    Finding::in_file("duplicate_block", run.path.as_str(), Some(run.first), text)
}
#[derive(Clone, Debug)]
struct Run {
    path: String,
    first: usize,
    last: usize,
    count: usize,
    starts: Vec<usize>,
    other: (String, usize),
}

pub fn findings(
    context: &RuleContext<'_>,
    corpus: &BTreeMap<String, Vec<CorpusFile>>,
    tick: &mut dyn FnMut() -> Result<(), RuleError>,
) -> Result<Vec<Finding>, RuleError> {
    let mut output = Vec::new();
    let mut total_fresh = 0usize;
    for (lang, changed_files) in context.changes {
        let profile = context
            .langs
            .get(lang)
            .ok_or_else(|| RuleError::InvalidConfig(format!("missing language profile: {lang}")))?;
        let import_line = profile
            .get("import_line")
            .and_then(Value::as_str)
            .map(re)
            .transpose()
            .map_err(|e| RuleError::InvalidConfig(format!("invalid import_line profile: {e}")))?;
        let files = corpus.get(lang).map(Vec::as_slice).unwrap_or(&[]);
        // The nolint_ban rule is Go-only: golangci-lint is the linter whose //nolint directive it guards.
        let check_nolint = lang == "go" && nolint_ban_on(context.limits)?;
        let mut nolints: BTreeMap<String, Vec<usize>> = BTreeMap::new();
        let mut kept: BTreeMap<String, Vec<Kept>> = BTreeMap::new();
        let mut marks = BTreeMap::new();
        let mut local = Vec::new();
        for file in files {
            tick()?;
            let is_changed = changed_files.contains_key(&file.path);
            if is_changed && check_nolint {
                match markers::nolint_lines(&file.text) {
                    Ok(found) => {
                        nolints.insert(file.path.clone(), found);
                    }
                    Err(error) => local.push(Finding::in_file(
                        "measure",
                        file.path.as_str(),
                        None,
                        format!("{}: can't check for //nolint ({error})", file.path),
                    )),
                }
            }
            match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                base_lines(&file.text, profile, import_line.as_ref())
            })) {
                Ok(lines) => {
                    kept.insert(file.path.clone(), lines);
                    if is_changed {
                        marks.insert(file.path.clone(), marker_list(&file.text, profile));
                    }
                }
                Err(_) => {
                    if is_changed {
                        local.push(Finding::in_file(
                            "measure",
                            file.path.as_str(),
                            None,
                            format!(
                                "{}: can't check for duplicates (normalization failed)",
                                file.path
                            ),
                        ))
                    }
                }
            }
        }
        let pct = context
            .limits
            .get("dup_common_pct")
            .and_then(Value::as_u64)
            .and_then(|n| usize::try_from(n).ok())
            .ok_or_else(|| RuleError::InvalidConfig("invalid limit dup_common_pct".into()))?;
        let min = context
            .limits
            .get("dup_common_min_files_count")
            .and_then(Value::as_u64)
            .and_then(|n| usize::try_from(n).ok())
            .ok_or_else(|| {
                RuleError::InvalidConfig("invalid limit dup_common_min_files_count".into())
            })?;
        let size = context
            .limits
            .get("dup_window_lines")
            .and_then(Value::as_u64)
            .and_then(|n| usize::try_from(n).ok())
            .filter(|n| *n > 0)
            .ok_or_else(|| RuleError::InvalidConfig("invalid limit dup_window_lines".into()))?;
        let threshold = min.max(ceil_pct(pct, kept.len()));
        let mut counts: HashMap<String, HashSet<String>> = HashMap::new();
        for (path, lines) in &kept {
            for line in lines {
                counts
                    .entry(line.line.clone())
                    .or_default()
                    .insert(path.clone());
            }
        }
        let common: HashSet<String> = counts
            .into_iter()
            .filter_map(|(line, paths)| (paths.len() >= threshold).then_some(line))
            .collect();
        let compact: BTreeMap<String, Vec<Kept>> = kept
            .iter()
            .map(|(p, ls)| {
                (
                    p.clone(),
                    ls.iter()
                        .filter(|l| !common.contains(&l.line))
                        .cloned()
                        .collect(),
                )
            })
            .collect();
        let mut index: HashMap<Vec<String>, Vec<Place>> = HashMap::new();
        for (path, lines) in &compact {
            for i in 0..lines.len().saturating_sub(size - 1) {
                let key: Vec<String> = lines[i..i + size].iter().map(|l| l.line.clone()).collect();
                index.entry(key).or_default().push(Place {
                    path: path.clone(),
                    first: lines[i].number,
                    last: lines[i + size - 1].number,
                });
            }
        }
        let mut runs: Vec<Run> = Vec::new();
        for (path, changed) in changed_files {
            let Some(lines) = compact.get(path) else {
                continue;
            };
            let ws: Vec<(Vec<String>, usize, usize)> = if size == 0 {
                Vec::new()
            } else {
                (0..lines.len().saturating_sub(size - 1))
                    .map(|i| {
                        (
                            lines[i..i + size].iter().map(|l| l.line.clone()).collect(),
                            lines[i].number,
                            lines[i + size - 1].number,
                        )
                    })
                    .collect()
            };
            let mut run_index: Option<usize> = None;
            for (i, (key, first, last)) in ws.iter().enumerate() {
                let judged = lines[i..i + size]
                    .iter()
                    .all(|l| changed.contains(&l.number));
                let others: Vec<&Place> = if judged {
                    index
                        .get(key)
                        .into_iter()
                        .flatten()
                        .filter(|p| p.path != *path || p.last < *first || p.first > *last)
                        .collect()
                } else {
                    Vec::new()
                };
                if others.is_empty() {
                    run_index = None;
                    continue;
                }
                let other = others
                    .iter()
                    .map(|p| (p.path.clone(), p.first))
                    .min()
                    .unwrap();
                if let Some(index) = run_index {
                    let r = &mut runs[index];
                    r.last = *last;
                    r.count += 1;
                    r.starts.push(*first)
                } else {
                    let r = Run {
                        path: path.clone(),
                        first: *first,
                        last: *last,
                        count: size,
                        starts: vec![*first],
                        other,
                    };
                    runs.push(r);
                    run_index = Some(runs.len() - 1)
                }
            }
        }
        let mut free = Vec::new();
        for r in runs {
            let line_numbers: Vec<usize> = compact
                .get(&r.path)
                .into_iter()
                .flatten()
                .map(|l| l.number)
                .collect();
            let released = marks
                .get(&r.path)
                .into_iter()
                .flatten()
                .any(|m| marker_releases(*m, r.first, r.last, &line_numbers));
            if !released {
                free.push(r)
            }
        }
        let live: HashSet<(String, usize)> = free
            .iter()
            .flat_map(|r| r.starts.iter().map(|s| (r.path.clone(), *s)))
            .collect();
        for r in free {
            if live.contains(&(r.other.0.clone(), r.other.1))
                && (r.other.0.as_str(), r.other.1) < (r.path.as_str(), r.first)
            {
                continue;
            }
            local.push(finding(&r, profile));
        }
        for (path, changed) in changed_files {
            for (line, valid, _) in marks.get(path).into_iter().flatten() {
                if changed.contains(line) {
                    total_fresh += 1;
                    if !valid {
                        local.push(Finding::in_file(
                            "dup_marker",
                            path.as_str(),
                            Some(*line),
                            format!("{path}:{line}: dup-ok marker without a reason"),
                        ));
                    }
                }
            }
        }
        for (path, changed) in changed_files {
            for line in nolints.get(path).into_iter().flatten() {
                if changed.contains(line) {
                    local.push(Finding::in_file(
                        "nolint_ban",
                        path.as_str(),
                        Some(*line),
                        format!("{path}:{line}: //nolint comment is banned: it makes golangci-lint skip the code under it, so the gate can't see what it hides; fix the finding instead"),
                    ));
                }
            }
        }
        output.extend(local);
    }
    let maximum = context
        .limits
        .get("marker_new_max")
        .and_then(Value::as_u64)
        .and_then(|n| usize::try_from(n).ok())
        .ok_or_else(|| RuleError::InvalidConfig("invalid limit marker_new_max".into()))?;
    if total_fresh > maximum {
        output.push(Finding::of_change(
            "dup_marker",
            format!("{total_fresh} new dup-ok markers; at most {maximum} per change"),
        ));
    }
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::static_rules::ChangedFile;
    use std::collections::BTreeSet;
    fn profile() -> Value {
        let all: Value = serde_json::from_str(include_str!("../../qg_langs.json")).unwrap();
        all["typescript"].clone()
    }
    fn limits() -> Value {
        serde_json::json!({"dup_common_pct":100,"dup_common_min_files_count":2,"dup_window_lines":2,"marker_new_max":5})
    }
    #[test]
    fn duplicate_run_counts_overlapping_windows_as_all_eight_lines() {
        let all: Value = serde_json::from_str(include_str!("../../qg_langs.json")).unwrap();
        let profile = all["python"].clone();
        let langs = serde_json::json!({"python": profile});
        let mut lim = limits();
        lim["dup_window_lines"] = Value::from(6);
        lim["dup_common_min_files_count"] = Value::from(5);
        let source = format!(
            "def copy(a):\n{}    return a\n",
            (0..6)
                .map(|i| format!("    dup_{i} = a + {i}\n"))
                .collect::<String>()
        );
        let paths = ["pkg/first.py", "pkg/second.py"];
        let line_set: BTreeSet<usize> = (1..=8).collect();
        let changes = BTreeMap::from([(
            "python".into(),
            paths
                .into_iter()
                .map(|p| (p.to_owned(), line_set.clone()))
                .collect(),
        )]);
        let order: Vec<ChangedFile> = paths
            .iter()
            .map(|p| ChangedFile {
                language: "python".into(),
                path: (*p).into(),
                lines: line_set.clone(),
            })
            .collect();
        let texts = BTreeMap::from(paths.map(|p| (p.to_owned(), source.clone())));
        let base = BTreeMap::new();
        let ctx = RuleContext {
            changes: &changes,
            change_order: &order,
            texts: &texts,
            langs: &langs,
            limits: &lim,
            base_texts: &base,
            language_limits: None,
            language_notes: None,
        };
        let mut corpus_files: Vec<CorpusFile> = paths
            .iter()
            .map(|p| CorpusFile {
                path: (*p).into(),
                text: source.clone(),
            })
            .collect();
        corpus_files.extend((0..5).map(|i| CorpusFile {
            path: format!("empty-{i}.py"),
            text: String::new(),
        }));
        let corpus = BTreeMap::from([("python".into(), corpus_files)]);
        let mut tick = || Ok(());
        let found = findings(&ctx, &corpus, &mut tick).unwrap();
        assert_eq!(found.len(), 1);
        assert!(
            found[0].text.contains("8 lines repeat pkg/second.py:1"),
            "{found:?}"
        );
    }
    #[test]
    fn same_file_copy_is_found_and_a_reasoned_marker_releases_it() {
        let p = profile();
        let langs = serde_json::json!({"typescript":p});
        let lim = limits();
        let mut changes = BTreeMap::new();
        changes.insert(
            "typescript".into(),
            BTreeMap::from([("a.ts".into(), BTreeSet::from([2usize, 3]))]),
        );
        let order = [ChangedFile {
            language: "typescript".into(),
            path: "a.ts".into(),
            lines: BTreeSet::from([2, 3]),
        }];
        let text = "// dup-ok: intentional\nalpha();\nbeta();\nalpha();\nbeta();\n";
        let texts = BTreeMap::from([("a.ts".into(), text.to_owned())]);
        let base = BTreeMap::new();
        let ctx = RuleContext {
            changes: &changes,
            change_order: &order,
            texts: &texts,
            langs: &langs,
            limits: &lim,
            base_texts: &base,
            language_limits: None,
            language_notes: None,
        };
        let corpus = BTreeMap::from([(
            "typescript".into(),
            vec![CorpusFile {
                path: "a.ts".into(),
                text: text.into(),
            }],
        )]);
        let mut tick = || Ok(());
        assert!(findings(&ctx, &corpus, &mut tick).unwrap().is_empty());
    }
    #[test]
    fn new_marker_without_reason_is_a_finding() {
        let p = profile();
        let raw = "// dup-ok:\nalpha();\n";
        let marks = marker_list(raw, &p);
        assert_eq!(marks, vec![(1, false, false)]);
    }
}
