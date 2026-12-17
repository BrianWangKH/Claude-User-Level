//! The settings the tool reads from the home: the hooks section of config/home.json with the mode's local file laid over
//! it. Mirrors gate-runner-core's config_merge (mode DEV reads config/local.json when it exists, TEST reads
//! config/local.test.json and refuses a missing one; dicts merge key by key, other values replace, "_" keys in the local
//! file are comments). Kept here, not imported: the session tool depends on no gate crate, whose sandbox dependencies
//! an agent's build can't fetch.

use related_tests_core::Naming;
use serde_json::{Map, Value};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};

const HOME_CONFIG: &str = "config/home.json";
const MODE_FILE: &str = "config/mode";

/// What the tool reads: the test file globs (related_tests_file_globs) and the naming settings.
pub struct Settings {
    pub file_globs: Vec<String>,
    pub naming: Naming,
}

/// The Claude home: the home of the installed binary (`<home>/scripts/bin/related-tests`), else the source tree this
/// binary was built from (`src/`). Its config/home.json must exist.
pub fn root() -> Result<PathBuf, String> {
    // nosemgrep: current-exe — locates installed resources; source selection is not an authorization decision.
    let home = match env::current_exe().ok().as_deref().and_then(installed_home) {
        Some(home) => home,
        None => Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../..")
            .canonicalize()
            .map_err(|error| format!("can't locate the Claude home: {error}"))?,
    };
    if home.join(HOME_CONFIG).is_file() {
        Ok(home)
    } else {
        Err(format!("{} has no {HOME_CONFIG}", home.display()))
    }
}

fn installed_home(exe: &Path) -> Option<PathBuf> {
    let bin = exe.parent()?;
    let scripts = bin.parent()?;
    let named = exe.file_name()? == "related-tests" && bin.file_name()? == "bin" && scripts.file_name()? == "scripts";
    named.then(|| scripts.parent().map(Path::to_path_buf)).flatten()
}

fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|error| format!("{}: can't read ({error})", path.display()))?;
    serde_json::from_str(&text).map_err(|error| format!("{}: not valid JSON ({error})", path.display()))
}

fn mode(home: &Path) -> Result<String, String> {
    let path = home.join(MODE_FILE);
    match fs::read_to_string(&path) {
        Ok(text) => match text.trim() {
            "DEV" | "TEST" => Ok(text.trim().to_string()),
            other => Err(format!("{}: config mode {other:?} is invalid", path.display())),
        },
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok("DEV".to_string()),
        Err(error) => Err(format!("{}: can't read config mode ({error})", path.display())),
    }
}

fn local(home: &Path) -> Result<Option<Value>, String> {
    let (name, required) = if mode(home)? == "TEST" { ("local.test.json", true) } else { ("local.json", false) };
    let path = home.join("config").join(name);
    if !path.exists() {
        return if required {
            Err(format!("{}: missing; config mode TEST refuses fallback", path.display()))
        } else {
            Ok(None)
        };
    }
    let value = read_json(&path)?;
    if value.is_object() {
        Ok(Some(value))
    } else {
        Err(format!("{}: not a JSON object of sections", path.display()))
    }
}

fn merge_over(dst: &mut Value, src: &Value) {
    match (dst.as_object_mut(), src.as_object()) {
        (Some(target), Some(over)) => {
            for (key, value) in over.iter().filter(|(key, _)| !key.starts_with('_')) {
                match target.get_mut(key) {
                    Some(old) => merge_over(old, value),
                    None => {
                        target.insert(key.clone(), value.clone());
                    }
                }
            }
        }
        _ => *dst = src.clone(),
    }
}

/// config/home.json with the mode's local file laid over it.
fn load(home: &Path) -> Result<Value, String> {
    let mut doc = read_json(&home.join(HOME_CONFIG))?;
    if let Some(over) = local(home)? {
        merge_over(&mut doc, &over);
    }
    Ok(doc)
}

fn strings(section: &Map<String, Value>, key: &str) -> Result<Vec<String>, String> {
    section
        .get(key)
        .and_then(Value::as_array)
        .and_then(|items| items.iter().map(|item| item.as_str().map(str::to_string)).collect::<Option<Vec<String>>>())
        .ok_or_else(|| format!("config/home.json hooks.{key} must be a list of strings"))
}

/// The tool's settings from the hooks section of the home (local file included).
pub fn settings(home: &Path) -> Result<Settings, String> {
    let doc = load(home)?;
    let hooks = doc
        .get("hooks")
        .and_then(Value::as_object)
        .ok_or_else(|| format!("{} has no hooks section", home.join(HOME_CONFIG).display()))?;
    Ok(Settings {
        file_globs: strings(hooks, "related_tests_file_globs")?,
        naming: Naming {
            unnamed_suffixes: strings(hooks, "related_tests_unnamed_suffixes")?,
            generic_stems: strings(hooks, "related_tests_generic_stems")?,
        },
    })
}
