//! The tool placeholders of a profile's commands: `{uv}`, `{go}` and the like are replaced by the program's absolute path
//! (home.json toolchains "tools", local.json applied), as qg_common.resolveTools and tool_paths.toolPath do. A bare
//! program name that is not on PATH is NotOnPath: the language has no usable tool, so it is skipped. A path that is not an
//! executable, a name that is neither bare nor a path, or an unknown placeholder is a Problem: an error, never a skip.

use crate::placeholders::{parse, Seg};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

/// The one placeholder that is a directory and no program: the installed wheels (config/wheels.py).
pub const WHEELS: &str = "wheels";

/// Why a tool placeholder can't be resolved; the message is the text the gate reports.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ToolError {
    /// A bare program name that is not on PATH: the tool is not installed here (skipped).
    NotOnPath(String),
    /// A configuration problem (error).
    Problem(String),
}

/// The runtime fields a command key may use (qg_common.PLACEHOLDERS_BY_KEY); any other field name is a tool name.
pub fn runtime_names(key: &str) -> &'static [&'static str] {
    match key {
        "coverage" => &["repo", "root", "report", "report_dir", "workers", "changed_dirs"],
        "test" | "suite" => &["repo", "root", "workers"],
        "checks" => &["repo", "root"],
        _ => &["repo", "root", "report", "report_dir"],
    }
}

/// The value with every string in it resolved: tool fields to absolute paths, runtime fields kept as `{name}`, `{{ }}`
/// kept as they are (the runtime fill reads them). `where_` names the value in errors.
pub fn resolve_value(value: &Value, tools: &BTreeMap<String, String>, runtime: &[&str], where_: &str) -> Result<Value, ToolError> {
    match value {
        Value::String(text) => resolve_text(text, tools, runtime, where_).map(Value::String),
        Value::Array(items) => items
            .iter()
            .enumerate()
            .map(|(i, item)| resolve_value(item, tools, runtime, &format!("{where_}[{i}]")))
            .collect::<Result<Vec<Value>, ToolError>>()
            .map(Value::Array),
        Value::Object(entries) => {
            let mut out = Map::new();
            for (key, item) in entries {
                out.insert(key.clone(), resolve_value(item, tools, runtime, &format!("{where_}.{key}"))?);
            }
            Ok(Value::Object(out))
        }
        other => Ok(other.clone()),
    }
}

fn resolve_text(text: &str, tools: &BTreeMap<String, String>, runtime: &[&str], where_: &str) -> Result<String, ToolError> {
    let segments = parse(text).map_err(|e| ToolError::Problem(format!("{where_}: {e}")))?;
    let mut out = String::new();
    for seg in segments {
        match seg {
            Seg::Lit(literal) => out.push_str(&escape(&literal)),
            Seg::Field(name) if runtime.contains(&name.as_str()) => {
                out.push('{');
                out.push_str(&name);
                out.push('}');
            }
            Seg::Field(name) => match tools.get(&name) {
                Some(dir) if name == WHEELS => out.push_str(&escape(&account_path(dir).display().to_string())),
                Some(program) => out.push_str(&escape(&resolve_program(&name, program, where_)?)),
                None => {
                    let known: Vec<&str> = tools.keys().map(String::as_str).collect();
                    return Err(ToolError::Problem(format!(
                        "unknown placeholder {{{name}}} in {where_} (tools in config/home.json toolchains: {}; runtime: {})",
                        known.join(", "),
                        runtime.join(", ")
                    )));
                }
            },
        }
    }
    Ok(out)
}

/// Doubles the braces of a value that is put back into a template (so the runtime fill reads it as literal text).
fn escape(text: &str) -> String {
    text.replace('{', "{{").replace('}', "}}")
}

/// The absolute path of one tool's program (tool_paths.toolPath).
fn resolve_program(name: &str, program: &str, where_: &str) -> Result<String, ToolError> {
    let local = "set it in config/local.json: {\"toolchains\": {\"tools\": {\"NAME\": \"<absolute path>\"}}}";
    if program.starts_with('~') || program.starts_with('/') {
        let found = expand_home(program);
        return if is_executable(&found) {
            Ok(found.display().to_string())
        } else {
            Err(ToolError::Problem(format!(
                "tool {{{name}}} needed by {where_}: {program:?} is not an executable file; {}",
                local.replace("NAME", name)
            )))
        };
    }
    if program.contains('/') {
        return Err(ToolError::Problem(format!(
            "tool {{{name}}} needed by {where_}: {program:?} is neither a bare name nor an absolute or ~ path"
        )));
    }
    match find_on_path(program) {
        Some(found) => Ok(found.display().to_string()),
        None => Err(ToolError::NotOnPath(format!(
            "tool {{{name}}} needed by {where_}: {program:?} is not on PATH; {}",
            local.replace("NAME", name)
        ))),
    }
}

/// `~` and `~/...` expand to HOME; any other `~user` form is left alone (and then is no executable).
fn expand_home(program: &str) -> PathBuf {
    match (program.strip_prefix('~'), env::var_os("HOME")) {
        (Some(rest), Some(home)) if rest.is_empty() || rest.starts_with('/') => {
            PathBuf::from(home).join(rest.trim_start_matches('/'))
        }
        _ => PathBuf::from(program),
    }
}

/// Like expand_home, but `~` is the account's home (/etc/passwd) even when HOME is replaced, as config/wheels.py does.
pub(crate) fn account_path(path: &str) -> PathBuf {
    let home = path.strip_prefix('~').filter(|rest| rest.is_empty() || rest.starts_with('/'));
    match (home, account_home()) {
        (Some(rest), Some(home)) => home.join(rest.trim_start_matches('/')),
        _ => expand_home(path),
    }
}

fn account_home() -> Option<PathBuf> {
    let uid = crate::config::current_uid().to_string();
    let passwd = fs::read_to_string("/etc/passwd").ok()?;
    passwd.lines().find_map(|line| {
        let fields: Vec<&str> = line.split(':').collect();
        (fields.len() == 7 && fields[2] == uid).then(|| PathBuf::from(fields[5]))
    })
}

fn find_on_path(name: &str) -> Option<PathBuf> {
    let path = env::var_os("PATH")?;
    env::split_paths(&path)
        .filter(|dir| dir.is_absolute())
        .map(|dir| dir.join(name))
        .find(|candidate| is_executable(candidate))
}

fn is_executable(path: &Path) -> bool {
    fs::metadata(path)
        .map(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}
