//! Native config inventory command. Scanned files are data: this adapter never imports or runs them.

mod cli;
mod tree;

use config_inventory_core::python_ast::{self, PythonFacts};
use config_inventory_core::text::{self, ScanOptions};
use config_inventory_core::{
    glob_match, ignore_rules_of, ignored_path, Entries, IgnoreRule, Inventory, ReferenceLookup,
};
use serde_json::Value;
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

const RULES_FILE: &str = "config/registry/path-refs.json";
const SELF: &str = "hooks/tools/config-inventory.py";
const SNAPSHOT: &str = "hooks/tests/config-inventory.snapshot.json";

#[cfg(test)]
#[path = "../../../tests/config_inventory_cli_tests.rs"]
mod cli_tests;
#[cfg(test)]
#[allow(dead_code, clippy::duplicate_mod)]
#[path = "../../../tests/config_inventory_tree_tests.rs"]
mod tree_tests;

fn main() {
    std::process::exit(run());
}

fn run() -> i32 {
    let trusted_root = application_root();
    let default_root = trusted_root.clone();
    // nosemgrep: args — the tool parses caller-supplied CLI options and paths, not security policy.
    let parsed = match cli::parse_args(env::args().skip(1), default_root) {
        Ok(cli::ParseOutcome::Help(text)) => {
            print!("{text}");
            return 0;
        }
        Ok(cli::ParseOutcome::Run(args)) => args,
        Err(error) => {
            eprint!("{}", error.stderr);
            return error.exit_code;
        }
    };

    let scanned = match tree::Tree::new(&parsed.root) {
        Ok(tree) => tree,
        Err(error) => {
            eprintln!("config-inventory: {}", error);
            return 2;
        }
    };
    let trusted = match tree::Tree::new(&trusted_root) {
        Ok(tree) => tree,
        Err(error) => {
            eprintln!(
                "config-inventory: trusted home {}: {error}",
                trusted_root.display()
            );
            return 2;
        }
    };

    let registry_path = trusted.root().join(RULES_FILE);
    let rules = match read_json(&trusted, RULES_FILE) {
        Ok(value) => value,
        Err(error) => {
            eprintln!("config-inventory: {}: {error}", registry_path.display());
            return 2;
        }
    };
    if let Err(error) = validate_rules(&rules) {
        eprintln!("config-inventory: {}: {error}", registry_path.display());
        return 2;
    }
    let root_facts = match scanned.discover() {
        Ok(facts) => facts,
        Err(error) => {
            eprintln!("config-inventory: {}: {error}", scanned.root().display());
            return 2;
        }
    };
    let inventory = match scan(&scanned, &root_facts, &rules) {
        Ok(inventory) => inventory,
        Err(error) => {
            eprintln!("config-inventory: {error}");
            return 2;
        }
    };

    let snapshot = if parsed.report {
        Entries::new()
    } else {
        read_snapshot(&scanned)
    };
    let forbidden_categories = string_array(&rules, "forbidden_categories");
    let label = registry_path.display().to_string();
    let result = cli::evaluate(
        &inventory.entries,
        &snapshot,
        &parsed,
        &forbidden_categories,
        &label,
    );
    if let Some(contents) = result.snapshot_to_write.as_deref() {
        if let Err(error) = write_snapshot(&scanned, contents) {
            eprintln!(
                "config-inventory: {}: {error}",
                scanned.root().join(SNAPSHOT).display()
            );
            return 1;
        }
    }
    print!("{}", result.stdout);
    result.exit_code
}

fn scan(
    tree: &tree::Tree,
    discovered: &tree::TreeFacts,
    rules: &Value,
) -> Result<Inventory, String> {
    let mut inventory = Inventory::default();
    let lookup = TreeReferenceLookup::new(tree, rules);
    let config_names: BTreeSet<String> = discovered
        .settings_files
        .iter()
        .chain(discovered.template_files.iter())
        .filter_map(|path| Path::new(path).file_name())
        .filter_map(|name| name.to_str())
        .map(str::to_owned)
        .collect();
    let home_docs = json_documents(tree, &discovered.settings_files);
    let template_docs = json_documents(tree, &discovered.template_files);
    let all_docs: Vec<Value> = home_docs
        .iter()
        .chain(template_docs.iter())
        .map(|(_, value)| value.clone())
        .collect();
    let defaults = text::number_defaults(&home_docs);
    let keys = text::key_names(&all_docs);
    let generated = generated_lines(tree, &discovered.scanned_files)?;
    let home_search = match tree.homepath_source() {
        Ok(Some(source)) => python_ast::homepath_dirs(
            &tree
                .root()
                .join("hooks/lib/homepath.py")
                .display()
                .to_string(),
            &source,
        )
        .map_err(|error| error.0)?,
        Ok(None) => Vec::new(),
        Err(error) => {
            return Err(format!(
                "{}: can't be read as python ({error:?})",
                tree.root().join("hooks/lib/homepath.py").display()
            ));
        }
    };
    let third_party = set_from_array(rules, "third_party_modules");
    let home = env::var("HOME").unwrap_or_default();
    let py_facts = PythonFacts {
        config_names: config_names.clone(),
        keys,
        defaults: defaults.clone(),
        generated_lines: generated,
        home_modules: discovered.home_modules.iter().cloned().collect(),
        third_party,
        stdlib_modules: (*python_ast::cpython312_stdlib_names()).clone(),
        home_search,
    };
    for rel in &discovered.scanned_files {
        let Ok(source) = tree.read_text(rel) else {
            continue;
        };
        let path = Path::new(rel);
        let suffix = path.extension().and_then(|x| x.to_str()).unwrap_or("");
        let in_tests = rel.split('/').any(|part| part == "tests")
            || rel.ends_with(".test.ts")
            || rel.ends_with(".test.tsx");
        match suffix {
            "py" => {
                python_ast::scan_python(&mut inventory, rel, &source, in_tests, &py_facts, &lookup);
                // The Python adapter runs text references after its syntax-aware pass. The markdown
                // kind suppresses line-wide code scanning while retaining extension dispatch.
                text::scan_text(
                    &mut inventory,
                    &lookup,
                    rel,
                    &source,
                    &scan_options("markdown", in_tests, &home, &config_names, &defaults),
                );
            }
            "sh" => text::scan_text(
                &mut inventory,
                &lookup,
                rel,
                &source,
                &scan_options("shell", in_tests, &home, &config_names, &defaults),
            ),
            "ts" | "tsx" => {
                text::scan_text(
                    &mut inventory,
                    &lookup,
                    rel,
                    &source,
                    &scan_options("ts", in_tests, &home, &config_names, &defaults),
                );
                remove_generated_literals(
                    &mut inventory,
                    rel,
                    &source,
                    &py_facts.generated_lines,
                    &defaults,
                );
            }
            "md" => text::scan_text(
                &mut inventory,
                &lookup,
                rel,
                &source,
                &scan_options("markdown", in_tests, &home, &config_names, &defaults),
            ),
            // JSON and other files are reference-only in Python's scan dispatch. The `markdown`
            // kind leaves code counters off, while suffix-based reference forms still run.
            _ => text::scan_text(
                &mut inventory,
                &lookup,
                rel,
                &source,
                &scan_options("markdown", in_tests, &home, &config_names, &defaults),
            ),
        }
    }
    for rel in &discovered.ref_only_files {
        let Ok(source) = tree.read_text(rel) else {
            continue;
        };
        text::scan_text(
            &mut inventory,
            &lookup,
            rel,
            &source,
            &scan_options("markdown", false, &home, &config_names, &defaults),
        );
    }

    if let Ok(source) = tree.read_text(SELF) {
        if python_ast::parse_module(&source).is_ok() {
            python_ast::scan_python(&mut inventory, SELF, &source, false, &py_facts, &lookup);
            // SELF is parsed only to retain the Python import and join checks. Its literals are
            // deliberately not part of the inventory, because the Python adapter calls
            // pythonReferences here rather than pythonScan.
            for category in ["config_ref", "home_path", "state_ref"] {
                if let Some(files) = inventory.entries.get_mut(category) {
                    files.remove(SELF);
                    if files.is_empty() {
                        inventory.entries.remove(category);
                    }
                }
            }
        }
    }
    for name in tree::SETTINGS_FILES {
        settings_references(tree, &mut inventory, &lookup, &home, name);
    }
    Ok(inventory)
}

fn scan_options<'a>(
    kind: &'a str,
    in_tests: bool,
    home: &'a str,
    config_names: &'a BTreeSet<String>,
    defaults: &'a BTreeMap<String, Vec<String>>,
) -> ScanOptions<'a> {
    ScanOptions {
        kind,
        in_tests,
        home,
        config_names,
        defaults,
    }
}

struct TreeReferenceLookup<'a> {
    tree: &'a tree::Tree,
    runtime_tops: BTreeSet<String>,
    absent_paths: BTreeSet<String>,
    history_patterns: Vec<String>,
    ignore_cache: RefCell<BTreeMap<String, Vec<IgnoreRule>>>,
}

impl<'a> TreeReferenceLookup<'a> {
    fn new(tree: &'a tree::Tree, rules: &Value) -> Self {
        Self {
            tree,
            runtime_tops: set_from_array(rules, "runtime_tops"),
            absent_paths: set_from_array(rules, "absent_paths"),
            history_patterns: string_array(rules, "history_files"),
            ignore_cache: RefCell::new(BTreeMap::new()),
        }
    }

    fn ignore_rules(&self, directory: &str) -> Vec<IgnoreRule> {
        if let Some(rules) = self.ignore_cache.borrow().get(directory) {
            return rules.clone();
        }
        let rules = self
            .tree
            .ignore_text(directory)
            .map(|text| ignore_rules_of(text.lines()))
            .unwrap_or_default();
        self.ignore_cache
            .borrow_mut()
            .insert(directory.to_owned(), rules.clone());
        rules
    }
}

impl ReferenceLookup for TreeReferenceLookup<'_> {
    fn exists(&self, path: &str) -> bool {
        self.tree.exists(path)
    }
    fn is_file(&self, path: &str) -> bool {
        self.tree.is_file(path)
    }
    fn is_dir(&self, path: &str) -> bool {
        self.tree.is_dir(path)
    }
    fn is_gitignored(&self, path: &str) -> bool {
        let patterns_of = |directory: &str| self.ignore_rules(directory);
        let is_dir_at = |candidate: &str| self.tree.is_dir(candidate);
        ignored_path(&patterns_of, path, &is_dir_at)
    }
    fn is_history_file(&self, path: &str) -> bool {
        self.history_patterns
            .iter()
            .any(|pattern| glob_match(pattern, path) || pattern == path)
    }
    fn is_absent_path(&self, path: &str) -> bool {
        self.absent_paths.contains(path)
    }
    fn is_runtime_top(&self, top: &str) -> bool {
        self.runtime_tops.contains(top)
    }
}

fn json_documents(tree: &tree::Tree, files: &[String]) -> Vec<(String, Value)> {
    files
        .iter()
        .filter_map(|rel| {
            let text = tree.read_text(rel).ok()?;
            let value = serde_json::from_str(&text).ok()?;
            Some((format!("{rel}:"), value))
        })
        .collect()
}

fn generated_lines(
    tree: &tree::Tree,
    files: &[String],
) -> Result<BTreeMap<String, BTreeSet<usize>>, String> {
    let mut generated = BTreeMap::<String, BTreeSet<usize>>::new();
    for rel in files
        .iter()
        .filter(|rel| rel.starts_with("mods/") && (rel.ends_with(".ts") || rel.ends_with(".tsx")))
    {
        let Ok(source) = tree.read_text(rel) else {
            continue;
        };
        let lines: Vec<_> = source.lines().collect();
        for (start, line) in lines.iter().enumerate() {
            let words: Vec<_> = line.split_whitespace().collect();
            if words.len() != 4 || words[0] != "//" || words[1] != "mirror:begin" {
                continue;
            }
            let name = words[2];
            let marker = format!("// mirror:end {name}");
            let Some(end) = lines[start + 1..]
                .iter()
                .position(|candidate| candidate.trim() == marker)
                .map(|offset| start + 1 + offset)
            else {
                return Err(format!(
                    "{}: mirror {name} has no end marker",
                    tree.root().join(rel).display()
                ));
            };
            generated
                .entry(rel.clone())
                .or_default()
                .extend((start + 1)..=(end + 1));
        }
    }
    Ok(generated)
}

fn remove_generated_literals(
    inventory: &mut Inventory,
    rel: &str,
    source: &str,
    generated: &BTreeMap<String, BTreeSet<usize>>,
    defaults: &BTreeMap<String, Vec<String>>,
) {
    let Some(lines) = generated.get(rel) else {
        return;
    };
    let mut remove = BTreeMap::<String, u64>::new();
    for (lineno, line) in source.lines().enumerate() {
        if !lines.contains(&(lineno + 1)) {
            continue;
        }
        for (start, end, token) in numeric_tokens(line) {
            let previous = line[..start].chars().next_back();
            let next = line[end..].chars().next();
            if previous.is_some_and(|ch| ch == '.' || ch == '_' || ch.is_alphanumeric())
                || next.is_some_and(|ch| ch == '.' || ch == '_' || ch.is_alphanumeric())
            {
                continue;
            }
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
                *remove
                    .entry(format!("{shown} = {}", keys.join(", ")))
                    .or_default() += 1;
            }
        }
    }
    let Some(files) = inventory.entries.get_mut("literal") else {
        return;
    };
    let Some(tokens) = files.get_mut(rel) else {
        return;
    };
    for (token, count) in remove {
        if let Some(actual) = tokens.get_mut(&token) {
            if *actual <= count {
                tokens.remove(&token);
            } else {
                *actual -= count;
            }
        }
    }
    if tokens.is_empty() {
        files.remove(rel);
    }
    if files.is_empty() {
        inventory.entries.remove("literal");
    }
}

fn numeric_tokens(line: &str) -> Vec<(usize, usize, &str)> {
    let bytes = line.as_bytes();
    let mut found = Vec::new();
    let mut at = 0;
    while at < bytes.len() {
        if !bytes[at].is_ascii_digit() {
            at += 1;
            continue;
        }
        let start = at;
        while at < bytes.len() && bytes[at].is_ascii_digit() {
            at += 1;
        }
        if at + 1 < bytes.len() && bytes[at] == b'.' && bytes[at + 1].is_ascii_digit() {
            at += 1;
            while at < bytes.len() && bytes[at].is_ascii_digit() {
                at += 1;
            }
        }
        found.push((start, at, &line[start..at]));
    }
    found
}

fn settings_references(
    tree: &tree::Tree,
    inventory: &mut Inventory,
    facts: &dyn ReferenceLookup,
    home: &str,
    name: &str,
) {
    let text = match tree.read_text(name) {
        Ok(text) => text,
        Err(error) => {
            inventory.add(
                "ref_skipped",
                name,
                &format!(
                    "not readable here ({}): its commands were not checked",
                    io_error_name(&error)
                ),
                1,
            );
            return;
        }
    };
    let data = match serde_json::from_str::<Value>(&text) {
        Ok(data) => data,
        Err(error) => {
            inventory.add(
                "ref_skipped",
                name,
                &format!("not valid JSON ({error}): its commands were not checked"),
                1,
            );
            return;
        }
    };
    text::settings_values(inventory, facts, name, &text, &data, home);
}

fn read_json(tree: &tree::Tree, rel: &str) -> Result<Value, String> {
    let text = tree.read_text(rel).map_err(|error| error.to_string())?;
    serde_json::from_str(&text).map_err(|error| error.to_string())
}

fn read_snapshot(tree: &tree::Tree) -> Entries {
    tree.read_text(SNAPSHOT)
        .ok()
        .and_then(|text| serde_json::from_str::<Value>(&text).ok())
        .and_then(|value| value.get("entries").cloned())
        .and_then(|value| serde_json::from_value(value).ok())
        .unwrap_or_default()
}

fn write_snapshot(tree: &tree::Tree, contents: &str) -> io::Result<()> {
    let path = tree.root().join(SNAPSHOT);
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    fs::write(path, contents)
}

fn string_array(value: &Value, key: &str) -> Vec<String> {
    value
        .get(key)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}

fn validate_rules(value: &Value) -> Result<(), String> {
    let object = value
        .as_object()
        .ok_or_else(|| "registry must be a JSON object".to_owned())?;
    for key in [
        "runtime_tops",
        "history_files",
        "absent_paths",
        "forbidden_categories",
        "third_party_modules",
    ] {
        let values = object
            .get(key)
            .and_then(Value::as_array)
            .ok_or_else(|| format!("{key} must be a JSON array of strings"))?;
        if values.iter().any(|value| !value.is_string()) {
            return Err(format!("{key} must be a JSON array of strings"));
        }
    }
    Ok(())
}

fn set_from_array(value: &Value, key: &str) -> BTreeSet<String> {
    string_array(value, key).into_iter().collect()
}

fn io_error_name(error: &io::Error) -> &'static str {
    match error.kind() {
        io::ErrorKind::NotFound => "FileNotFoundError",
        io::ErrorKind::PermissionDenied => "PermissionError",
        io::ErrorKind::InvalidData => "UnicodeDecodeError",
        _ => "OSError",
    }
}

fn application_root() -> PathBuf {
    // nosemgrep: current-exe — locates the installed tool's resource tree; it is not an authorization check.
    if let Ok(executable) = env::current_exe() {
        for parent in executable.ancestors() {
            if parent.join("hooks/lib/homepath.py").is_file() {
                return parent.to_path_buf();
            }
        }
    }
    // Cargo-run binaries use the checked-in package root. An installed standalone binary must
    // live beneath its home tree so an executable ancestor can identify that trusted root; the
    // scanned --root is never used to select policy.
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..")
}
