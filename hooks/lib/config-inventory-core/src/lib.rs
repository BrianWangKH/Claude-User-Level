//! Pure config inventory rules. Filesystem discovery, Python/text parsing, and CLI behavior belong to the caller.

use serde_json::{Map, Number, Value};
use std::collections::{BTreeMap, BTreeSet};

pub const SNAPSHOT: &str = "hooks/tests/config-inventory.snapshot.json";
pub const SELF: &str = "hooks/tools/config-inventory.py";
pub const SELF_TEST: &str = "hooks/tests/test_config_inventory.py";
pub const ENFORCED: &[&str] = &[
    "config_ref",
    "home_path",
    "env_read",
    "env_set",
    "fallback",
    "literal",
    "static_value",
    "missing_ref",
];
pub const SNAPSHOT_COMMENT: &str = "Accepted differences of the home config inventory, written by hooks/tools/config-inventory.py --write-snapshot; the test suite fails on any difference. Adding needs --allow-new and a reason in the commit.";

pub mod python_ast;
pub mod text;
const SETTINGS_FILES: &[&str] = &["settings.json"];

pub type TokenCounts = BTreeMap<String, u64>;
pub type FileEntries = BTreeMap<String, TokenCounts>;
pub type Entries = BTreeMap<String, FileEntries>;

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Inventory {
    pub entries: Entries,
}

impl Inventory {
    pub fn add(&mut self, category: &str, rel: &str, token: &str, n: u64) {
        let count = self
            .entries
            .entry(category.into())
            .or_default()
            .entry(rel.into())
            .or_default()
            .entry(token.into())
            .or_default();
        *count += n;
    }

    pub fn unchecked(&mut self, rel: &str, reason: &str) {
        self.add("ref_unchecked", rel, reason, 1);
    }

    pub fn env(&mut self, rel: &str, category: &str, name: &str, in_tests: bool) {
        if ["IFS", "PWD", "OLDPWD", "RANDOM", "LINENO"].contains(&name) {
            return;
        }
        let target = if in_tests && category == "env_set" {
            "test_env_set"
        } else {
            category
        };
        self.add(target, rel, name, 1);
    }

    pub fn number(
        &mut self,
        rel: &str,
        value: &str,
        category: &str,
        lineno: usize,
        defaults: &BTreeMap<String, Vec<String>>,
        generated: &BTreeMap<String, BTreeSet<usize>>,
    ) {
        if let Some(keys) = defaults.get(value).filter(|keys| !keys.is_empty()) {
            if !generated
                .get(rel)
                .is_some_and(|lines| lines.contains(&lineno))
            {
                self.add(category, rel, &format!("{value} = {}", keys.join(", ")), 1);
            }
        }
    }
}

pub fn forbidden(entries: &Entries, categories: &[String]) -> Entries {
    categories
        .iter()
        .filter_map(|c| entries.get(c).map(|e| (c.clone(), e.clone())))
        .filter(|(_, e)| !e.is_empty())
        .collect()
}

pub fn enforced(entries: &Entries) -> Entries {
    ENFORCED
        .iter()
        .filter_map(|c| entries.get(*c).map(|e| ((*c).to_owned(), e.clone())))
        .filter(|(_, e)| !e.is_empty())
        .collect()
}

pub fn flatten(entries: &Entries) -> BTreeMap<(String, String, String), u64> {
    let mut flat = BTreeMap::new();
    for (category, files) in entries {
        for (file, tokens) in files {
            for (token, count) in tokens {
                flat.insert((category.clone(), file.clone(), token.clone()), *count);
            }
        }
    }
    flat
}

pub fn compare(current: &Entries, snapshot: &Entries) -> (Vec<String>, Vec<String>) {
    let cur = flatten(current);
    let old = flatten(snapshot);
    let mut new = Vec::new();
    let mut gone = Vec::new();
    for ((category, file, token), count) in &cur {
        let prior = old
            .get(&(category.clone(), file.clone(), token.clone()))
            .copied()
            .unwrap_or(0);
        if count > &prior {
            new.push(format!("{category} {file}: {token} (+{})", count - prior));
        }
    }
    for ((category, file, token), count) in &old {
        let now = cur
            .get(&(category.clone(), file.clone(), token.clone()))
            .copied()
            .unwrap_or(0);
        if count > &now {
            gone.push(format!("{category} {file}: {token} (-{})", count - now));
        }
    }
    (new, gone)
}

pub fn by_token(files: &FileEntries) -> TokenCounts {
    let mut totals = TokenCounts::new();
    for tokens in files.values() {
        for (token, n) in tokens {
            *totals.entry(token.clone()).or_default() += n;
        }
    }
    totals
}

pub fn counts_by_category(entries: &Entries) -> BTreeMap<String, u64> {
    entries
        .iter()
        .map(|(c, files)| (c.clone(), files.values().flat_map(|t| t.values()).sum()))
        .collect()
}

/// Python-compatible `json.dumps(..., indent=1, sort_keys=True, ensure_ascii=False)` snapshot bytes.
pub fn snapshot_text(entries: &Entries) -> String {
    let mut root = Map::new();
    root.insert("_comment".into(), Value::String(SNAPSHOT_COMMENT.into()));
    root.insert("entries".into(), entries_value(entries));
    let mut out = String::new();
    write_pretty(&Value::Object(root), 0, &mut out);
    out.push('\n');
    out
}

fn entries_value(entries: &Entries) -> Value {
    let mut cats = Map::new();
    for (category, files) in entries {
        let mut fs = Map::new();
        for (file, tokens) in files {
            let mut ts = Map::new();
            for (token, count) in tokens {
                ts.insert(token.clone(), Number::from(*count).into());
            }
            fs.insert(file.clone(), Value::Object(ts));
        }
        cats.insert(category.clone(), Value::Object(fs));
    }
    Value::Object(cats)
}

fn write_pretty(value: &Value, depth: usize, out: &mut String) {
    match value {
        Value::Object(map) if !map.is_empty() => {
            out.push('{');
            for (i, (key, val)) in map.iter().enumerate() {
                out.push('\n');
                spaces(out, depth + 1);
                out.push_str(&serde_json::to_string(key).unwrap());
                out.push_str(": ");
                write_pretty(val, depth + 1, out);
                if i + 1 != map.len() {
                    out.push(',');
                }
            }
            out.push('\n');
            spaces(out, depth);
            out.push('}');
        }
        Value::Array(items) if !items.is_empty() => {
            out.push('[');
            for (i, val) in items.iter().enumerate() {
                out.push('\n');
                spaces(out, depth + 1);
                write_pretty(val, depth + 1, out);
                if i + 1 != items.len() {
                    out.push(',');
                }
            }
            out.push('\n');
            spaces(out, depth);
            out.push(']');
        }
        _ => out.push_str(&serde_json::to_string(value).unwrap()),
    }
}
fn spaces(out: &mut String, depth: usize) {
    out.extend(std::iter::repeat_n(' ', depth));
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct IgnoreRule {
    pub negated: bool,
    pub directory_only: bool,
    pub anchored: bool,
    pub glob: String,
}

pub fn ignore_rule(line: &str) -> Option<IgnoreRule> {
    let line = line.trim_end_matches(char::is_whitespace);
    if line.is_empty() || line.starts_with('#') {
        return None;
    }
    let negated = line.starts_with('!');
    let body = if negated { &line[1..] } else { line };
    let directory_only = body.ends_with('/');
    let body = body.trim_end_matches('/');
    let anchored = body.contains('/');
    let body = body.trim_start_matches('/');
    if body.is_empty() {
        None
    } else {
        Some(IgnoreRule {
            negated,
            directory_only,
            anchored,
            glob: body.into(),
        })
    }
}
pub fn ignore_rules_of<'a>(lines: impl IntoIterator<Item = &'a str>) -> Vec<IgnoreRule> {
    lines.into_iter().filter_map(ignore_rule).collect()
}

pub fn glob_match(glob: &str, path: &str) -> bool {
    let g: Vec<char> = glob.chars().collect();
    let p: Vec<char> = path.chars().collect();
    let mut memo = BTreeMap::new();
    glob_dp(&g, &p, 0, 0, &mut memo)
}
fn glob_dp(
    g: &[char],
    p: &[char],
    gi: usize,
    pi: usize,
    memo: &mut BTreeMap<(usize, usize), bool>,
) -> bool {
    if let Some(found) = memo.get(&(gi, pi)) {
        return *found;
    }
    let result = glob_dp_uncached(g, p, gi, pi, memo);
    memo.insert((gi, pi), result);
    result
}
fn glob_dp_uncached(
    g: &[char],
    p: &[char],
    gi: usize,
    pi: usize,
    memo: &mut BTreeMap<(usize, usize), bool>,
) -> bool {
    if gi == g.len() {
        return pi == p.len();
    }
    if g[gi] == '*' {
        let double = g.get(gi + 1) == Some(&'*');
        let next = gi + if double { 2 } else { 1 };
        if glob_dp(g, p, next, pi, memo) {
            return true;
        }
        let mut at = pi;
        while at < p.len() && (double || p[at] != '/') {
            at += 1;
            if glob_dp(g, p, next, at, memo) {
                return true;
            }
        }
        return false;
    }
    if pi == p.len() {
        return false;
    }
    if g[gi] == '?' {
        return p[pi] != '/' && glob_dp(g, p, gi + 1, pi + 1, memo);
    }
    if g[gi] == '[' {
        if let Some(end) = g[gi + 1..].iter().position(|c| *c == ']') {
            let close = gi + 1 + end;
            let mut class = g[gi + 1..close].to_vec();
            if let Some(not) = class.iter_mut().find(|ch| **ch == '!') {
                *not = '^';
            }
            let negated = class.first().is_some_and(|c| *c == '^');
            if negated {
                class.remove(0);
            }
            let matched = class_contains(&class, p[pi]);
            return p[pi] != '/' && (matched != negated) && glob_dp(g, p, close + 1, pi + 1, memo);
        }
    }
    g[gi] == p[pi] && glob_dp(g, p, gi + 1, pi + 1, memo)
}
fn class_contains(class: &[char], ch: char) -> bool {
    let mut i = 0;
    while i < class.len() {
        if i + 2 < class.len() && class[i + 1] == '-' {
            if class[i] <= ch && ch <= class[i + 2] {
                return true;
            }
            i += 3;
        } else {
            if class[i] == ch {
                return true;
            }
            i += 1;
        }
    }
    false
}

pub fn ignored_at(
    patterns_of: &impl Fn(&str) -> Vec<IgnoreRule>,
    parts: &[&str],
    is_dir: bool,
) -> bool {
    let mut ignored = false;
    for depth in 0..parts.len() {
        let sub = parts[depth..].join("/");
        let directory = if depth == 0 {
            ".".to_owned()
        } else {
            parts[..depth].join("/")
        };
        for rule in patterns_of(&directory) {
            if rule.directory_only && !is_dir {
                continue;
            }
            if glob_match(
                &rule.glob,
                if rule.anchored {
                    &sub
                } else {
                    parts[parts.len() - 1]
                },
            ) {
                ignored = !rule.negated;
            }
        }
    }
    ignored
}
pub fn ignored_path(
    patterns_of: &impl Fn(&str) -> Vec<IgnoreRule>,
    rel: &str,
    is_dir_at: &impl Fn(&str) -> bool,
) -> bool {
    let parts: Vec<&str> = rel
        .split('/')
        .filter(|p| !p.is_empty() && *p != ".")
        .collect();
    for level in 1..=parts.len() {
        let path = parts[..level].join("/");
        let is_dir = level < parts.len() || is_dir_at(&path);
        if ignored_at(patterns_of, &parts[..level], is_dir) {
            return true;
        }
    }
    false
}

#[derive(Clone, Debug, Default)]
pub struct ReferenceFacts {
    pub exists: BTreeSet<String>,
    pub directories: BTreeSet<String>,
    pub runtime_tops: BTreeSet<String>,
    pub absent_paths: BTreeSet<String>,
    pub gitignored: BTreeSet<String>,
    pub history_files: BTreeSet<String>,
}

/// On-demand path facts used by the reference classifiers. Production callers can query a live
/// tree; tests use `ReferenceFacts` as a deterministic set-backed implementation.
pub trait ReferenceLookup {
    fn exists(&self, path: &str) -> bool;
    fn is_file(&self, path: &str) -> bool;
    fn is_dir(&self, path: &str) -> bool;
    fn is_gitignored(&self, path: &str) -> bool;
    fn is_history_file(&self, path: &str) -> bool;
    fn is_absent_path(&self, path: &str) -> bool;
    fn is_runtime_top(&self, top: &str) -> bool;
}

impl ReferenceLookup for ReferenceFacts {
    fn exists(&self, path: &str) -> bool {
        self.exists.contains(path) || self.directories.contains(path)
    }
    fn is_file(&self, path: &str) -> bool {
        self.exists.contains(path) && !self.directories.contains(path)
    }
    fn is_dir(&self, path: &str) -> bool {
        self.directories.contains(path)
            || self
                .exists
                .iter()
                .any(|candidate| candidate.starts_with(&format!("{path}/")))
    }
    fn is_gitignored(&self, path: &str) -> bool {
        self.gitignored.contains(path)
    }
    fn is_history_file(&self, path: &str) -> bool {
        self.history_files.contains(path)
    }
    fn is_absent_path(&self, path: &str) -> bool {
        self.absent_paths.contains(path)
    }
    fn is_runtime_top(&self, top: &str) -> bool {
        self.runtime_tops.contains(top)
    }
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RefResult {
    Checked(&'static str),
    Unchecked(&'static str),
    Missing(String),
}

pub fn check_ref(
    inventory: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    lineno: usize,
    candidates: &[String],
    shown: &str,
    form: &str,
) -> RefResult {
    let inside: Vec<_> = candidates
        .iter()
        .filter(|c| *c != ".." && !c.starts_with("../"))
        .collect();
    let Some(first) = inside.first() else {
        inventory.unchecked(rel, "outside the tree");
        return RefResult::Unchecked("outside the tree");
    };
    if facts.is_absent_path(first) {
        if facts.exists(first) {
            let finding = format!("line {lineno}: {shown} ({form}; absent path present)");
            inventory.add("missing_ref", rel, &finding, 1);
            RefResult::Missing(finding)
        } else {
            inventory.add("ref_checked", rel, "absent path", 1);
            RefResult::Checked("absent path")
        }
    } else if inside.iter().any(|c| facts.exists(c)) {
        inventory.add("ref_checked", rel, form, 1);
        RefResult::Checked("exists")
    } else {
        unfound_check(inventory, facts, rel, lineno, first, shown, form)
    }
}
fn unfound_check(
    inventory: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    lineno: usize,
    target: &str,
    shown: &str,
    form: &str,
) -> RefResult {
    let top = target.split('/').next().unwrap_or("");
    if facts.is_runtime_top(top) {
        inventory.unchecked(rel, "runtime path");
        RefResult::Unchecked("runtime path")
    } else if SETTINGS_FILES.contains(&top) {
        inventory.unchecked(rel, "settings file not visible here");
        RefResult::Unchecked("settings file not visible here")
    } else if facts.is_gitignored(target) {
        inventory.unchecked(rel, "gitignored");
        RefResult::Unchecked("gitignored")
    } else {
        let finding = format!("line {lineno}: {shown} ({form})");
        inventory.add("missing_ref", rel, &finding, 1);
        RefResult::Missing(finding)
    }
}

#[cfg(test)]
#[path = "../../../tests/config_inventory_core_tests.rs"]
mod parity_tests;

#[cfg(test)]
#[path = "../../../tests/config_inventory_ast_tests.rs"]
mod ast_tests;
