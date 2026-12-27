//! The language profile a coverage run uses (qg_common.mergedEntry, languageConfigs): the home toolchain profile of the
//! language with the repo's languages.<lang> entry (.claude/quality-gates.json) laid over it, key by key; a repo key
//! replaces the profile's key wholesale. A language the repo turns off, or an entry that is not an object, is an error.
//! A profile of toolchains.chosen_languages counts only in a repo whose file names that language with its key `language`.

use crate::config::HomeConfig;
use crate::placeholders::{self, REPORT_DIR};
use crate::tools::{resolve_value, runtime_names, ToolError};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::fs;
use std::io::ErrorKind;
use std::path::{Component, Path};

/// The repo's config file, relative to the repo root (qg_common.CONFIG_FILE).
pub const CONFIG_FILE: &str = ".claude/quality-gates.json";
/// The keys whose commands get their tool placeholders resolved (qg_common.COMMAND_KEYS).
pub const COMMAND_KEYS: [&str; 6] = ["coverage", "test", "suite", "checks", "go_bin", "env"];

/// One language's merged profile.
#[derive(Clone, Debug)]
pub struct Profile {
    pub lang: String,
    pub map: Map<String, Value>,
}

/// What the repo's config file says of its languages.
#[derive(Clone, Debug, Default)]
pub struct RepoLanguages {
    /// The `languages` object.
    pub entries: Map<String, Value>,
    /// The key `language`: the language the repo chooses for its runs. None when absent or no string (the driver refuses that).
    pub chosen: Option<String>,
}

impl From<Map<String, Value>> for RepoLanguages {
    fn from(entries: Map<String, Value>) -> RepoLanguages {
        RepoLanguages { entries, chosen: None }
    }
}

/// The languages of the repo's config file; an absent file or key is empty.
pub fn repo_languages(repo: &Path) -> Result<RepoLanguages, String> {
    let path = repo.join(CONFIG_FILE);
    let text = match fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(RepoLanguages::default()),
        Err(e) => return Err(format!("{}: can't be read ({e})", path.display())),
    };
    let value: Value = serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))?;
    let top = value
        .as_object()
        .ok_or_else(|| format!("{}: the top level must be an object", path.display()))?;
    let entries = match top.get("languages") {
        None | Some(Value::Null) => Map::new(),
        Some(Value::Object(languages)) => languages.clone(),
        Some(_) => return Err(format!("{CONFIG_FILE}: languages must be an object")),
    };
    Ok(RepoLanguages { entries, chosen: top.get("language").and_then(Value::as_str).map(str::to_string) })
}

/// The merged profile of `lang`: the home profile (absent: empty) with the repo's entry over it.
pub fn load(home: &HomeConfig, languages: &RepoLanguages, lang: &str) -> Result<Profile, String> {
    let chosen = home.chosen_profiles.get(lang).filter(|_| languages.chosen.as_deref() == Some(lang));
    let base = chosen.or_else(|| home.profiles.get(lang)).cloned().unwrap_or_default();
    let map = match languages.entries.get(lang) {
        None => base,
        Some(Value::Bool(false)) => {
            return Err(format!("languages.{lang} is false in {CONFIG_FILE}: the language is turned off, so it has no coverage run"))
        }
        Some(Value::Object(entry)) => {
            let mut merged = base;
            merged.extend(entry.iter().map(|(key, value)| (key.clone(), value.clone())));
            merged
        }
        Some(_) => return Err(format!("{CONFIG_FILE}: languages.{lang} must be an object or false")),
    };
    Ok(Profile { lang: lang.to_string(), map })
}

impl Profile {
    fn problem(&self, key: &str, what: &str) -> String {
        format!("languages.{}.{key} {what}", self.lang)
    }

    /// The key's command as argv; None when the key is absent, null or an empty list (Python: `not entry.get(key)`).
    pub fn argv(&self, key: &str) -> Result<Option<Vec<String>>, String> {
        match self.map.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::Array(items)) if items.is_empty() => Ok(None),
            Some(Value::Array(items)) => items
                .iter()
                .map(|item| item.as_str().map(str::to_string))
                .collect::<Option<Vec<String>>>()
                .map(Some)
                .ok_or_else(|| self.problem(key, "must be a list of strings")),
            Some(_) => Err(self.problem(key, "must be a list of strings")),
        }
    }

    /// A string key; None when absent or null.
    pub fn text(&self, key: &str) -> Result<Option<String>, String> {
        match self.map.get(key) {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(text)) => Ok(Some(text.clone())),
            Some(_) => Err(self.problem(key, "must be a string")),
        }
    }

    /// The `env` key: variables the command gets, as (name, value) pairs in config order.
    pub fn env(&self) -> Result<Vec<(String, String)>, String> {
        match self.map.get("env") {
            None | Some(Value::Null) => Ok(Vec::new()),
            Some(Value::Object(entries)) => entries
                .iter()
                .map(|(name, value)| match value.as_str() {
                    Some(text) => Ok((name.clone(), text.to_string())),
                    None => Err(self.problem(&format!("env.{name}"), "must be a string")),
                })
                .collect(),
            Some(_) => Err(self.problem("env", "must be an object of strings")),
        }
    }

    /// `failed_exit_codes`: the exit codes that mean a test failed; absent means none.
    pub fn failed_codes(&self) -> Result<Vec<i32>, String> {
        match self.map.get("failed_exit_codes") {
            None | Some(Value::Null) => Ok(Vec::new()),
            Some(Value::Array(items)) => items
                .iter()
                .map(|item| item.as_i64().and_then(|n| i32::try_from(n).ok()))
                .collect::<Option<Vec<i32>>>()
                .ok_or_else(|| self.problem("failed_exit_codes", "must be a list of integers")),
            Some(_) => Err(self.problem("failed_exit_codes", "must be a list of integers")),
        }
    }

    /// The profile with the tool placeholders of its command keys resolved (tools.rs).
    pub fn resolve(&self, tools: &BTreeMap<String, String>) -> Result<Profile, ToolError> {
        let mut map = self.map.clone();
        for key in COMMAND_KEYS {
            if let Some(value) = map.get(key).cloned() {
                let where_ = format!("languages.{}.{key}", self.lang);
                let resolved = resolve_value(&value, tools, runtime_names(key), &where_)?;
                map.insert(key.to_string(), resolved);
            }
        }
        Ok(Profile { lang: self.lang.clone(), map })
    }

    /// The report shape of the coverage command (qg_common.checkCoverageReport): `coverage_file` is a relative path with
    /// no `..` segment, and it goes together with {report_dir} in the command, neither without the other.
    pub fn check_report_shape(&self, coverage: &[String]) -> Result<(), String> {
        let mut uses_dir = false;
        for item in coverage {
            if placeholders::names(item)?.iter().any(|name| name == REPORT_DIR) {
                uses_dir = true;
            }
        }
        match self.text("coverage_file")? {
            Some(name) => {
                if !is_relative_inside(&name) {
                    return Err(format!(
                        "languages.{}.coverage_file must be a non-empty relative path with no '..' segment, got {name:?}",
                        self.lang
                    ));
                }
                if !uses_dir {
                    return Err(format!(
                        "languages.{}.coverage_file is set but its coverage command has no {{{REPORT_DIR}}} to write it in",
                        self.lang
                    ));
                }
                Ok(())
            }
            None if uses_dir => Err(format!(
                "languages.{}.coverage uses {{{REPORT_DIR}}} but coverage_file is missing: name the report file inside it",
                self.lang
            )),
            None => Ok(()),
        }
    }
}

/// True for a non-empty relative path with no `..` component (qg_common.isRelativeInside).
fn is_relative_inside(name: &str) -> bool {
    let path = Path::new(name);
    !name.is_empty() && !path.is_absolute() && !path.components().any(|c| c == Component::ParentDir)
}
