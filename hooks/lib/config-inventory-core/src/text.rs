//! Pure scanners for non-Python config inventory inputs. Callers supply file text and tree facts.
use crate::{check_ref, Inventory, ReferenceLookup};
use regex::Regex;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::{LazyLock, Mutex};

const SMALL_INT: i64 = 100;
const UNIT_CONSTANTS: &[i64] = &[60, 100, 1000, 1024, 3600, 86400];

fn re(pattern: &str) -> Regex {
    static CACHE: LazyLock<Mutex<BTreeMap<String, Regex>>> =
        LazyLock::new(|| Mutex::new(BTreeMap::new()));
    let mut cache = CACHE.lock().expect("regex cache lock");
    cache
        .entry(pattern.to_owned())
        .or_insert_with(|| Regex::new(pattern).expect("static regex"))
        .clone()
}

pub fn json_strings(node: &Value, key: &str, out: &mut Vec<(String, String)>) {
    match node {
        Value::Object(m) => {
            for (k, v) in m {
                json_strings(v, k, out);
            }
        }
        Value::Array(a) => {
            for v in a {
                json_strings(v, key, out);
            }
        }
        Value::String(s) => out.push((key.to_owned(), s.clone())),
        _ => {}
    }
}

pub fn line_of(text: &str, value: &str) -> usize {
    let needle = serde_json::to_string(value).unwrap_or_default();
    let needle = needle.get(1..needle.len().saturating_sub(1)).unwrap_or("");
    text.find(needle)
        .map_or(0, |i| text[..i].matches('\n').count() + 1)
}

pub fn key_names(documents: &[Value]) -> BTreeSet<String> {
    fn walk(v: &Value, out: &mut BTreeSet<String>) {
        match v {
            Value::Object(m) => {
                for (k, v) in m {
                    out.insert(k.clone());
                    walk(v, out);
                }
            }
            Value::Array(a) => {
                for v in a {
                    walk(v, out);
                }
            }
            _ => {}
        }
    }
    let mut out = BTreeSet::new();
    for v in documents {
        walk(v, &mut out);
    }
    out.remove("_comment");
    out
}

pub fn number_defaults(documents: &[(String, Value)]) -> BTreeMap<String, Vec<String>> {
    fn walk(v: &Value, where_: &str, out: &mut BTreeMap<String, BTreeSet<String>>) {
        match v {
            Value::Number(n) => {
                if let Some(x) = n.as_i64() {
                    if x.unsigned_abs() >= SMALL_INT as u64 && !UNIT_CONSTANTS.contains(&x) {
                        out.entry(x.to_string()).or_default().insert(where_.into());
                    }
                } else if let Some(x) = n.as_f64() {
                    if x.fract() == 0.0 {
                        if x.abs() >= SMALL_INT as f64
                            && !UNIT_CONSTANTS.iter().any(|&unit| x == unit as f64)
                        {
                            out.entry(format!("{x:.0}"))
                                .or_default()
                                .insert(where_.into());
                        }
                    } else if x != 0.5 {
                        out.entry(x.to_string()).or_default().insert(where_.into());
                    }
                }
            }
            Value::Object(m) => {
                for (k, v) in m {
                    let next = if where_.ends_with(':') {
                        format!("{where_}{k}")
                    } else {
                        format!("{where_}.{k}")
                    };
                    walk(v, &next, out);
                }
            }
            Value::Array(a) => {
                for (i, v) in a.iter().enumerate() {
                    walk(v, &format!("{where_}[{i}]"), out);
                }
            }
            _ => {}
        }
    }
    let mut found = BTreeMap::<String, BTreeSet<String>>::new();
    for (where_, doc) in documents {
        walk(doc, where_, &mut found);
    }
    found
        .into_iter()
        .map(|(k, v)| (k, v.into_iter().collect()))
        .collect()
}

fn home_pattern(home: &str) -> Regex {
    let mut prefixes = vec![
        "~".to_owned(),
        r"\$HOME".to_owned(),
        r"\$\{HOME\}".to_owned(),
    ];
    if !["", "/", "~"].contains(&home) {
        prefixes.push(regex::escape(home));
    }
    re(&format!(
        r"(?:^|[^\w$~])((?:{})/\.claude(?:/([\w./-]*))?)",
        prefixes.join("|")
    ))
}

fn home_paths(
    inv: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    lineno: usize,
    line: &str,
    home: &Regex,
) {
    let history = facts.is_history_file(rel);
    for cap in home.captures_iter(line) {
        let reference = cap.get(1).unwrap();
        let mut raw = cap.get(2).map_or("", |x| x.as_str()).to_owned();
        if line
            .as_bytes()
            .get(reference.end())
            .is_some_and(|b| b"<>{}*?$[]".contains(b))
        {
            raw = raw.rsplit_once('/').map_or("", |x| x.0).to_owned();
        }
        let raw = raw.trim_end_matches(['.', '/']);
        if raw.is_empty() {
            continue;
        }
        if raw.starts_with("hooks/") {
            inv.add("hook_ref", rel, raw, 1);
        }
        let shown = format!("~/.claude/{raw}");
        if history {
            inv.unchecked(rel, "history file");
            continue;
        }
        check_ref(
            inv,
            facts,
            rel,
            lineno,
            &[norm_join("", raw)],
            &shown,
            "home path",
        );
    }
}

fn json_name(s: &str) -> Vec<String> {
    let r = re(r"[\w./\\-]+\.json\b");
    let whole = re(r"(?:^|[/\\])([\w.-]+\.json)$");
    r.find_iter(s)
        .filter_map(|m| {
            whole
                .captures(m.as_str())
                .and_then(|c| c.get(1))
                .map(|x| x.as_str().to_owned())
        })
        .filter(|n| !n.starts_with(['.', '-']))
        .collect()
}

fn scan_refs(
    inv: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    text: &str,
    home: &Regex,
) {
    if rel == crate::SELF
        || rel == crate::SELF_TEST
        || rel == crate::SNAPSHOT
        || facts.is_gitignored(rel)
    {
        return;
    }
    for (i, line) in text.lines().enumerate() {
        home_paths(inv, facts, rel, i + 1, line, home);
    }
    let path = Path::new(rel);
    if path.extension().and_then(|s| s.to_str()) == Some("md") {
        markdown(inv, facts, rel, text);
    }
    if path.extension().and_then(|s| s.to_str()) == Some("sh") {
        shell_paths(inv, facts, rel, text);
    }
    if path.extension().and_then(|s| s.to_str()) == Some("ts")
        || path.extension().and_then(|s| s.to_str()) == Some("tsx")
    {
        ts_imports(inv, facts, rel, text);
    }
    if path.extension().and_then(|s| s.to_str()) == Some("json") && rel.starts_with("mods/") {
        mod_json(inv, facts, rel, text);
    }
}

fn norm_join(base: &str, tail: &str) -> String {
    let joined = format!("{base}/{tail}");
    let mut parts: Vec<String> = Vec::new();
    for p in joined.split('/') {
        match p {
            "" | "." => {}
            ".." => {
                if parts.last().is_some_and(|part| part != "..") {
                    parts.pop();
                } else {
                    parts.push("..".to_owned());
                }
            }
            _ => parts.push(p.to_owned()),
        }
    }
    parts.join("/")
}
fn check(
    inv: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    line: usize,
    c: Vec<String>,
    shown: &str,
    form: &str,
) {
    check_ref(inv, facts, rel, line, &c, shown, form);
}
fn placeholder_prefix(s: &str) -> Option<String> {
    let mut kept = Vec::new();
    for part in s.split('/') {
        if part.chars().any(|c| "<>{}*?$[]".contains(c)) {
            return if kept.is_empty() {
                None
            } else {
                Some(kept.join("/"))
            };
        }
        kept.push(part);
    }
    Some(s.to_owned())
}

fn markdown(inv: &mut Inventory, facts: &dyn ReferenceLookup, rel: &str, text: &str) {
    let dir = rel.rsplit_once('/').map_or(".", |x| x.0);
    let parts: Vec<_> = rel.split('/').collect();
    let mut bases = vec![dir.to_owned()];
    if parts.first() == Some(&"skills") && parts.len() > 2 {
        bases.push(parts[..2].join("/"));
    }
    bases.push(".".into());
    let link_re = re(r#"\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)"#);
    let code_re = re(r"`([^`\n]+)`");
    let bare = re(r"[\w.-]+\.(?:md|py|sh|json|ts|tsx)$");
    let suffix = re(r":\d+(?::\d+)?$");
    let path_word = re(r"^[\w./<>{}*?$\[\]-]+$");
    let mut fence = false;
    let history = facts.is_history_file(rel);
    for (i, line) in text.lines().enumerate() {
        let n = i + 1;
        let trim = line.trim_start();
        if trim.starts_with("```") || trim.starts_with("~~~") {
            fence = !fence;
            continue;
        }
        if fence {
            continue;
        }
        for c in link_re.captures_iter(line) {
            let target = c.get(1).unwrap().as_str();
            let clean = target.split(['#', '?']).next().unwrap_or("");
            if clean.is_empty()
                || target.contains("://")
                || ["/", "~", "$"].iter().any(|p| clean.starts_with(p))
            {
                continue;
            }
            if let Some(prefix) = placeholder_prefix(clean) {
                check(
                    inv,
                    facts,
                    rel,
                    n,
                    vec![norm_join(dir, &prefix)],
                    target,
                    "md link",
                );
            } else {
                inv.unchecked(rel, "placeholder");
            }
        }
        for c in code_re.captures_iter(line) {
            for raw in c[1].split_whitespace() {
                let word = suffix
                    .replace(raw.trim_matches(['"', '\'', '(', ')', ',', ';']), "")
                    .into_owned();
                if !word.contains('/') {
                    if bare.is_match(&word) {
                        inv.unchecked(rel, "bare file name");
                    }
                    continue;
                }
                if history {
                    inv.unchecked(rel, "history file");
                    continue;
                }
                if word.starts_with(['~', '$', '/'])
                    || word.contains("://")
                    || !path_word
                        .find(&word)
                        .is_some_and(|m| m.start() == 0 && m.end() == word.len())
                {
                    continue;
                }
                let Some(prefix) = placeholder_prefix(&word) else {
                    inv.unchecked(rel, "placeholder");
                    continue;
                };
                let dots = re(r"^(?:\.\.?/)*").find(&word).map_or("", |m| m.as_str());
                let rest = &word[dots.len()..];
                let first = if rest.contains('/') {
                    format!("{dots}{}", rest.split('/').next().unwrap_or(""))
                } else if !dots.is_empty() {
                    dots.to_owned()
                } else {
                    ".".into()
                };
                let considered = if dots.is_empty() {
                    &bases[..]
                } else {
                    &bases[..1]
                };
                let anchored: Vec<_> = considered
                    .iter()
                    .filter(|b| facts.exists(&norm_join(b, &first)))
                    .collect();
                if anchored.is_empty() {
                    inv.unchecked(rel, "no home anchor");
                } else {
                    check(
                        inv,
                        facts,
                        rel,
                        n,
                        anchored.iter().map(|b| norm_join(b, &prefix)).collect(),
                        &word,
                        "relative path",
                    );
                }
            }
        }
    }
}

fn shell_paths(inv: &mut Inventory, facts: &dyn ReferenceLookup, rel: &str, text: &str) {
    let dir = rel.rsplit_once('/').map_or(".", |x| x.0);
    let assign = re(r"^\s*(?:(?:local|readonly|export|declare)\s+)?([A-Za-z_]\w*)=(.*?)\s*;?\s*$");
    let self_path = re(
        r#"\$\(dirname\s+"?(?:\$\(readlink\s+-f\s+"?)?\$(?:0|\{0\}|\{BASH_SOURCE(?:\[0\])?\})"?\)?"?\)((?:/[\w.-]+)+)"#,
    );
    let var_path = re(r"\$(?:\{(\w+)\}|(\w+))((?:/[\w.-]*)+)");
    let self_ref = re(r"\$(?:0\b|\{0\}|\{BASH_SOURCE(?:\[0\])?\}|BASH_SOURCE\b)");
    let dirname_of = re(r#"^"?\$\(dirname\s+"?\$\{?(\w+)\}?"?\)"?$"#);
    let join_of = re(r#"^"?\$\{?(\w+)\}?((?:/[\w.-]*)+)"?$"#);
    let history = facts.is_history_file(rel);
    let mut locations = BTreeMap::<String, String>::new();
    for (idx, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        for c in self_path.captures_iter(line) {
            let tail = c.get(1).unwrap().as_str();
            if history {
                inv.unchecked(rel, "history file");
            } else {
                check(
                    inv,
                    facts,
                    rel,
                    idx + 1,
                    vec![norm_join(dir, tail)],
                    &format!("$(dirname $0){tail}"),
                    "shell path",
                );
            }
        }
        for c in var_path.captures_iter(line) {
            let name = c.get(1).or_else(|| c.get(2)).unwrap().as_str();
            if let Some(base) = locations.get(name) {
                let tail = c.get(3).unwrap().as_str();
                let end = c.get(0).unwrap().end();
                if line[end..]
                    .chars()
                    .next()
                    .is_some_and(|ch| "<>{}*?$[]".contains(ch))
                {
                    inv.unchecked(rel, "dynamic shell path");
                } else if history {
                    inv.unchecked(rel, "history file");
                } else {
                    check(
                        inv,
                        facts,
                        rel,
                        idx + 1,
                        vec![norm_join(base, tail)],
                        c.get(0).unwrap().as_str(),
                        "shell path",
                    );
                }
            }
        }
        if let Some(c) = assign.captures(line) {
            let name = c[1].to_owned();
            let value = c[2].trim();
            locations.remove(&name);
            let mut location = None;
            if self_ref.is_match(value) && value.contains("dirname") {
                let mut base = rel.to_owned();
                for _ in value.matches("dirname") {
                    base = norm_join(&base, "..");
                }
                let suffix = re(r#"\)\"?((?:/[\w.-]+)+)"#).captures(value);
                location = Some(suffix.map_or(base.clone(), |m| norm_join(&base, &m[1])));
            } else if let Some(m) = dirname_of.captures(value) {
                if let Some(base) = locations.get(&m[1]) {
                    location = Some(norm_join(base, ".."));
                }
            } else if let Some(m) = join_of.captures(value) {
                if let Some(base) = locations.get(&m[1]) {
                    location = Some(norm_join(base, &m[2]));
                }
            }
            if let Some(value) = location {
                locations.insert(name, value);
            }
        }
    }
}

fn ts_imports(inv: &mut Inventory, facts: &dyn ReferenceLookup, rel: &str, text: &str) {
    let import = re(r#"(?:\bfrom\s+|\bimport\s*\(?\s*|\brequire\(\s*)['"](\.{1,2}/[^'"]+)['"]"#);
    let dir = rel.rsplit_once('/').map_or(".", |x| x.0);
    let exts = [
        "",
        ".ts",
        ".tsx",
        ".d.ts",
        ".js",
        "/index.ts",
        "/index.tsx",
        "/index.d.ts",
    ];
    for (i, line) in text.lines().enumerate() {
        let s = line.trim();
        if s.starts_with("//") || s.starts_with('*') || s.starts_with("/*") {
            continue;
        }
        for c in import.captures_iter(s) {
            let spec = &c[1];
            let base = norm_join(dir, spec);
            check(
                inv,
                facts,
                rel,
                i + 1,
                exts.iter().map(|e| format!("{base}{e}")).collect(),
                spec,
                "ts import",
            );
        }
    }
}

fn mod_json(inv: &mut Inventory, facts: &dyn ReferenceLookup, rel: &str, text: &str) {
    let Ok(data) = serde_json::from_str::<Value>(text) else {
        return;
    };
    let dir = rel.rsplit_once('/').map_or(".", |x| x.0);
    let mut strings = Vec::new();
    json_strings(&data, "", &mut strings);
    for (_, v) in strings {
        if v.starts_with("./") || v.starts_with("../") {
            if let Some(p) = placeholder_prefix(&v) {
                check(
                    inv,
                    facts,
                    rel,
                    line_of(text, &v),
                    vec![norm_join(dir, &p)],
                    &v,
                    "mod json path",
                );
            } else {
                inv.unchecked(rel, "placeholder");
            }
        }
    }
}

/// Scan format independent text forms and common line based shell/TypeScript forms.
/// `kind` is `shell`, `ts`, `markdown`, `json`, or another text format.
pub struct ScanOptions<'a> {
    pub kind: &'a str,
    pub in_tests: bool,
    pub home: &'a str,
    pub config_names: &'a BTreeSet<String>,
    pub defaults: &'a BTreeMap<String, Vec<String>>,
}

fn number_tokens<'a>(line: &'a str, pattern: &'a Regex) -> impl Iterator<Item = &'a str> {
    let part_of_word = |ch: char| ch == '.' || ch == '_' || ch.is_alphanumeric();
    pattern.find_iter(line).filter_map(move |token| {
        let before = line[..token.start()].chars().next_back();
        let after = line[token.end()..].chars().next();
        (!before.is_some_and(part_of_word) && !after.is_some_and(part_of_word))
            .then(|| token.as_str())
    })
}

fn record_numbers(
    inventory: &mut Inventory,
    rel: &str,
    line: &str,
    pattern: &Regex,
    category: &str,
    defaults: &BTreeMap<String, Vec<String>>,
) {
    for token in number_tokens(line, pattern) {
        let (key, shown) = if token.contains('.') {
            let Ok(value) = token.parse::<f64>() else {
                continue;
            };
            (value.to_string(), format!("{value:?}"))
        } else {
            let digits = token.trim_start_matches('0');
            let digits = if digits.is_empty() { "0" } else { digits }.to_owned();
            (digits.clone(), digits)
        };
        if let Some(keys) = defaults.get(&key).filter(|keys| !keys.is_empty()) {
            inventory.add(category, rel, &format!("{shown} = {}", keys.join(", ")), 1);
        }
    }
}

pub fn scan_text(
    inv: &mut Inventory,
    facts: &dyn ReferenceLookup,
    rel: &str,
    text: &str,
    options: &ScanOptions<'_>,
) {
    let kind = options.kind;
    let in_tests = options.in_tests;
    let home = options.home;
    let config_names = options.config_names;
    let defaults = options.defaults;
    let home_re = home_pattern(home);
    let numbers = re(r"\d+(?:\.\d+)?");
    let home_string = re(r"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/[\w./-]*)?");
    let ts_env = re(r#"process\.env(?:\.([A-Z][A-Z0-9_]*)|\[\s*['"]([A-Z][A-Z0-9_]*)['"]\s*\])"#);
    let engine = re(r#"\$\.env\.(get|set)\(\s*['"]([A-Z][A-Z0-9_]*)['"]"#);
    let shell_set = re(
        r"(?:^|[\s;])(?:export\s+|unset\s+)?([A-Z][A-Z0-9_]*)=|(?:^|[\s;])unset\s+([A-Z][A-Z0-9_]*)",
    );
    let shell_read = re(r"\$\{?([A-Z][A-Z0-9_]*)");
    let fallback = re(r"\$\{([A-Z][A-Z0-9_]*):?-([^}]*)\}");
    for raw in text.lines() {
        let line = raw.trim();
        if kind == "markdown" {
            continue;
        }
        if line.is_empty()
            || line.starts_with('#') && kind == "shell"
            || kind == "ts"
                && (line.starts_with("//") || line.starts_with('*') || line.starts_with("/*"))
        {
            continue;
        }
        for m in home_string.find_iter(line) {
            let token = m.as_str().trim_end_matches(['.', '/']);
            inv.add("home_path", rel, token, 1);
        }
        for name in json_name(line) {
            inv.add(
                if config_names.contains(&name) {
                    "config_ref"
                } else {
                    "state_ref"
                },
                rel,
                &name,
                1,
            );
        }
        if kind == "shell" {
            for c in shell_set.captures_iter(line) {
                inv.env(
                    rel,
                    "env_set",
                    c.get(1).or_else(|| c.get(2)).unwrap().as_str(),
                    in_tests,
                );
            }
            for c in shell_read.captures_iter(line) {
                inv.env(rel, "env_read", &c[1], in_tests);
            }
            for c in fallback.captures_iter(line) {
                if !in_tests && !["IFS", "PWD", "OLDPWD", "RANDOM", "LINENO"].contains(&&c[1]) {
                    inv.add("fallback", rel, &format!("${} -> '{}'", &c[1], &c[2]), 1);
                }
            }
        }
        if kind == "ts" {
            for c in ts_env.captures_iter(line) {
                inv.env(
                    rel,
                    "env_read",
                    c.get(1).or_else(|| c.get(2)).unwrap().as_str(),
                    in_tests,
                );
            }
            for c in engine.captures_iter(line) {
                inv.env(
                    rel,
                    if &c[1] == "get" {
                        "env_read"
                    } else {
                        "env_set"
                    },
                    &c[2],
                    in_tests,
                );
            }
        }
        if !in_tests {
            record_numbers(inv, rel, line, &numbers, "literal", defaults);
        }
    }
    if kind == "markdown" {
        if let Some(rest) = text.strip_prefix("---\n") {
            if let Some((front, _)) = rest.split_once("\n---") {
                for line in front.lines() {
                    record_numbers(inv, rel, line, &numbers, "static_value", defaults);
                }
            }
        }
    }
    scan_refs(inv, facts, rel, text, &home_re);
}

/// Apply settings command structure: only command/Helper values are checked as home paths.
pub fn settings_values(
    inv: &mut Inventory,
    facts: &dyn ReferenceLookup,
    name: &str,
    text: &str,
    data: &Value,
    home: &str,
) {
    let home_re = home_pattern(home);
    let mut values = Vec::new();
    json_strings(data, "", &mut values);
    for (key, value) in values {
        if key == "command" || key.ends_with("Helper") {
            let line = line_of(text, &value);
            home_paths(inv, facts, name, line, &value, &home_re);
        } else if home_re.is_match(&value) {
            inv.unchecked(name, "settings value outside a command");
        }
    }
}
