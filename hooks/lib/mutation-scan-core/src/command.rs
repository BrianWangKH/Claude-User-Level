//! The language's test command for the mutant runs: the home toolchain profile with the repo's languages.<lang> over it
//! (coverage-gate-core's profile loader, read only), its tool placeholders resolved, and the exit-code and output rules
//! the outcomes are judged by. A language with no test command, or a tool that is not installed, is skipped (exit 3 of
//! the gate); a broken profile is an error. A `select` of kind pytest-contexts is read too:
//! its commands get the same tool placeholders.

use crate::contexts::{Naming, Related};
use crate::outcome::Rules;
use crate::scan::Stop;
use coverage_gate_core::profile;
use coverage_gate_core::tools::{resolve_value, ToolError};
use coverage_gate_core::HomeConfig;
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::path::Path;

/// The `select` kind that narrows the mutant runs to the tests that executed each line.
pub const SELECT_KIND: &str = "pytest-contexts";

/// The runtime fields a select.pytest command may use (kept in the argv until a run fills them).
const PYTEST_RUNTIME: &[&str] = &["repo", "root", "workers"];
/// The runtime fields a select.python command may use.
const PYTHON_RUNTIME: &[&str] = &["repo", "root"];

/// What a mutant run needs from the profile of its language.
#[derive(Clone, Debug)]
pub struct TestCommand {
    /// The test argv with its tool placeholders resolved; the runtime fields ({repo}, {root}, {workers}) are not filled.
    pub argv: Vec<String>,
    /// The command's working directory, relative to the checkout ("" for the root).
    pub cwd: String,
    /// The profile's env: variables the command gets, with the runtime fields still in them.
    pub env: Vec<(String, String)>,
    pub rules: Rules,
    /// The test selection of the language (`select`, kind pytest-contexts), None when every mutant runs the whole command.
    pub select: Option<SelectSpec>,
}

/// The pytest-contexts selection.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SelectSpec {
    /// select.pytest: the pytest command without test paths, tool placeholders resolved, runtime fields still in it.
    pub pytest: Vec<String>,
    /// select.python: the project's Python command that reads the coverage data, tool placeholders resolved.
    pub python: Vec<String>,
    /// select.test_dirs, test_files and test_names: the related test files of a line no test touches (contexts.rs).
    pub related: Related,
}

/// The test command of `language` for the checkout at `repo`.
pub fn load(home: &HomeConfig, repo: &Path, language: &str) -> Result<TestCommand, Stop> {
    if language.is_empty() || !language.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
        return Err(Stop::Error(format!("language {language:?} is not a plain name (letters, digits, - and _)")));
    }
    let languages = profile::repo_languages(repo).map_err(Stop::Error)?;
    let loaded = profile::load(home, &languages, language).map_err(Stop::Error)?;
    if loaded.argv("test").map_err(Stop::Error)?.is_none() {
        return Err(Stop::Skipped(format!(
            "no test command for {language}: neither the home toolchain profile (config/home.json toolchains) nor languages.{language} in .claude/quality-gates.json gives one"
        )));
    }
    let resolved = loaded.resolve(&home.tools).map_err(|error| match error {
        ToolError::NotOnPath(message) => Stop::Skipped(message),
        ToolError::Problem(message) => Stop::Error(message),
    })?;
    let argv = resolved.argv("test").map_err(Stop::Error)?.unwrap_or_default();
    if argv.is_empty() {
        return Err(Stop::Error(format!("languages.{language}.test is an empty command")));
    }
    Ok(TestCommand {
        argv,
        cwd: resolved.text("cwd").map_err(Stop::Error)?.unwrap_or_default(),
        env: resolved.env().map_err(Stop::Error)?,
        rules: Rules {
            failed_codes: resolved.failed_codes().map_err(Stop::Error)?,
            invalid_codes: int_list(&resolved.map, "invalid_exit_codes").map_err(Stop::Error)?,
            invalid_patterns: string_list(&resolved.map, "invalid_patterns").map_err(Stop::Error)?,
        },
        select: select_spec(&loaded.map, &home.tools, &home.hooks, language)?,
    })
}

/// The language's `select` when it is of kind pytest-contexts. Its commands get the tool placeholders resolved; a broken one is an error. The naming settings
/// (related_tests_unnamed_suffixes, related_tests_generic_stems) come from the home's hooks section.
fn select_spec(
    map: &Map<String, Value>,
    tools: &BTreeMap<String, String>,
    hooks: &Value,
    language: &str,
) -> Result<Option<SelectSpec>, Stop> {
    let Some(select) = map.get("select").and_then(Value::as_object) else {
        return Ok(None);
    };
    if select.get("kind").and_then(Value::as_str) != Some(SELECT_KIND) {
        return Ok(None);
    }
    let where_ = format!("languages.{language}.select");
    let pytest = select_argv(select, "pytest", tools, PYTEST_RUNTIME, &where_)?;
    let python = select_argv(select, "python", tools, PYTHON_RUNTIME, &where_)?;
    let related = Related {
        dirs: placeholder_list(select, "test_dirs", &["component"], &where_)?,
        files: placeholder_list(select, "test_files", &[], &where_)?,
        names: placeholder_list(select, "test_names", &["stem", "file"], &where_)?,
        naming: naming_of(hooks)?,
    };
    Ok(Some(SelectSpec { pytest, python, related }))
}

/// The naming settings of the home's hooks section: the list keys related_tests_unnamed_suffixes and
/// related_tests_generic_stems, each a list of strings.
fn naming_of(hooks: &Value) -> Result<Naming, Stop> {
    let list = |key: &str| -> Result<Vec<String>, Stop> {
        hooks
            .get(key)
            .and_then(Value::as_array)
            .and_then(|items| items.iter().map(|item| item.as_str().map(str::to_string)).collect::<Option<Vec<String>>>())
            .ok_or_else(|| Stop::Error(format!("config/home.json hooks.{key} must be a list of strings")))
    };
    Ok(Naming {
        unnamed_suffixes: list("related_tests_unnamed_suffixes")?,
        generic_stems: list("related_tests_generic_stems")?,
    })
}

/// A select key that is a list of strings, each naming only the placeholders `allowed` (without braces); absent is empty.
fn placeholder_list(select: &Map<String, Value>, key: &str, allowed: &[&str], where_: &str) -> Result<Vec<String>, Stop> {
    let items = match select.get(key) {
        None | Some(Value::Null) => return Ok(Vec::new()),
        Some(Value::Array(items)) => items
            .iter()
            .map(|item| item.as_str().map(str::to_string))
            .collect::<Option<Vec<String>>>()
            .ok_or_else(|| Stop::Error(format!("{where_}.{key} must be a list of strings")))?,
        Some(_) => return Err(Stop::Error(format!("{where_}.{key} must be a list of strings"))),
    };
    for item in &items {
        let mut rest = item.clone();
        for name in allowed {
            rest = rest.replace(&format!("{{{name}}}"), "");
        }
        if rest.contains(['{', '}']) {
            return Err(Stop::Error(format!("{where_}.{key} may name only {allowed:?} in braces, got {item:?}")));
        }
    }
    Ok(items)
}

/// One command of a select (`pytest` or `python`): a list of strings with its tool placeholders resolved.
fn select_argv(
    select: &Map<String, Value>,
    key: &str,
    tools: &BTreeMap<String, String>,
    runtime: &[&str],
    where_: &str,
) -> Result<Vec<String>, Stop> {
    let value = select.get(key).ok_or_else(|| Stop::Error(format!("{where_}.{key} is missing")))?;
    let resolved = resolve_value(value, tools, runtime, &format!("{where_}.{key}")).map_err(|error| match error {
        ToolError::NotOnPath(message) => Stop::Skipped(message),
        ToolError::Problem(message) => Stop::Error(message),
    })?;
    let items = resolved
        .as_array()
        .and_then(|items| items.iter().map(|item| item.as_str().map(str::to_string)).collect::<Option<Vec<String>>>())
        .ok_or_else(|| Stop::Error(format!("{where_}.{key} must be a list of strings")))?;
    if items.is_empty() {
        return Err(Stop::Error(format!("{where_}.{key} is an empty command")));
    }
    Ok(items)
}

/// A profile key that is a list of integers; absent or null is empty.
fn int_list(map: &Map<String, Value>, key: &str) -> Result<Vec<i32>, String> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::Array(items)) => items
            .iter()
            .map(|item| item.as_i64().and_then(|n| i32::try_from(n).ok()))
            .collect::<Option<Vec<i32>>>()
            .ok_or_else(|| format!("languages: {key} must be a list of integers")),
        Some(_) => Err(format!("languages: {key} must be a list of integers")),
    }
}

/// A profile key that is a list of strings; absent or null is empty.
fn string_list(map: &Map<String, Value>, key: &str) -> Result<Vec<String>, String> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::Array(items)) => items
            .iter()
            .map(|item| item.as_str().map(str::to_string))
            .collect::<Option<Vec<String>>>()
            .ok_or_else(|| format!("languages: {key} must be a list of strings")),
        Some(_) => Err(format!("languages: {key} must be a list of strings")),
    }
}
