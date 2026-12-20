//! The sandbox of the security scanners. The layer that runs a command is gate-runner-core's sandbox.rs (bwrap, and the
//! pinned Landlock launcher when configured); this file says what each scanner is granted, and reads the gate_sandbox
//! section the layer takes. A scanner reads only the copies the gate makes in its scratch directory (the scanned tree is
//! never given to it), its tool and the stores it reads, and writes only its scratch directory. No network.
//! Every path comes from config; nothing here names a location.

use crate::config::Config;
use serde_json::{Map, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub use gate_runner_core::sandbox::{bwrap_argv, Policy, Settings};
use gate_runner_core::seccomp::denied_names;

/// The config key of the git plumbing: a repository read, not a scanner, so it runs plain.
pub const GIT: &str = "git";

/// How the tools run: in the sandbox (the CLI, always: main.rs builds it with Config::from_sections), or plain. The
/// plain form is what library callers and the unit tests use (Config::from_section), like lint-gate's fake runner.
#[derive(Clone, Debug)]
pub enum Isolation {
    Sandboxed(Settings),
    Unsandboxed,
}

/// The gate_sandbox section as the sandbox layer reads it (the same keys as coverage-gate's config, read here too).
pub fn settings_from_section(section: &Value) -> Result<Settings, String> {
    let what = "gate_sandbox";
    let map = section
        .as_object()
        .ok_or_else(|| format!("{what} must be a JSON object"))?;
    let bwrap_path = text(map, "bwrap_path", what)?;
    if bwrap_path.is_empty() {
        return Err(format!("{what}.bwrap_path must be a non-empty string"));
    }
    Ok(Settings {
        bwrap_path,
        landlock_launcher_sha256: text(map, "landlock_launcher_sha256", what)?,
        hide: strings(map, "hide", what)?,
        home_read: strings(map, "home_read", what)?,
        home_write: strings(map, "home_write", what)?,
        hide_inside: strings(map, "hide_inside", what)?,
        protect: strings(map, "protect", what)?,
        env_set: pairs(map, "env_set", what)?,
        probe_timeout: Duration::from_secs(positive(map, "probe_timeout_seconds", what)?),
        not_started_exit_codes: ints(map, "not_started_exit_codes", what)?,
        not_started_patterns: strings(map, "not_started_patterns", what)?,
        seccomp_denied: denied_names(map)?,
    })
}

/// The settings a scanner runs under: gate_sandbox as it is, without its home_write grants (~/go and
/// ~/.cache/go-build serve the toolchains; a scanner writes only its scratch directory).
pub fn scanner_settings(settings: &Settings) -> Settings {
    Settings {
        home_write: Vec::new(),
        ..settings.clone()
    }
}

/// The policy of one scanner call, `tool` being its config key (security_gate.tools). Reads: the executable and what it
/// starts from (tool_paths), and the stores and files that scanner reads (below). Writes: the scratch directory only.
/// Every readable path must exist, else the call is an error naming it (the same as the stores and tools are).
///
/// - gitleaks: its rules file (gitleaks_config). It scans the flat copy in scratch.
/// - semgrep: each rule path of semgrep_rule_paths (its --config entries).
/// - osv_scanner: the offline store osv_db (the OSV_SCANNER_LOCAL_DB_CACHE_DIRECTORY the gate passes contains it).
/// - cargo_audit: the advisory database checkout (advisory_db, passed with --db).
/// - guarddog: the top-packages lists store (guarddog_lists, GUARDDOG_TOP_PACKAGES_CACHE_LOCATION), when installed. The
///   wheels it scans are copies in scratch.
pub fn scanner_policy(config: &Config, tool: &str, scratch: &Path) -> Result<Policy, String> {
    let mut readable = tool_paths(&config.tool(tool)?)?;
    match tool {
        "gitleaks" => readable.push(config.gitleaks_config()?),
        "semgrep" => readable.extend(config.semgrep_rules()?.into_iter().map(PathBuf::from)),
        "osv_scanner" => readable.push(config.store("osv_db")?),
        "cargo_audit" => readable.push(config.store("advisory_db")?),
        // A wheel's scan doesn't use the lists; a registry scan is skipped before it gets here when they are missing.
        "guarddog" if config.store_absent("guarddog_lists")? => {}
        "guarddog" => readable.push(config.store("guarddog_lists")?),
        other => return Err(format!("no sandbox policy for {other}: it is not a scanner")),
    }
    readable.sort();
    readable.dedup();
    if let Some(missing) = readable.iter().find(|path| !path.exists()) {
        return Err(format!("sandbox policy for {tool} needs {}, which does not exist", missing.display()));
    }
    if !scratch.is_dir() {
        return Err(format!("sandbox policy for {tool}: scratch directory {} does not exist", scratch.display()));
    }
    Ok(Policy {
        writable: vec![scratch.to_path_buf()],
        readable,
        protect: Vec::new(),
        tmp_dir: None,
        list_root_only: tool == "osv_scanner",
    })
}

/// The paths a tool needs to start: the executable as configured, and the file it resolves to (a link into its install).
/// A uv tool is a venv written by `uv tool install`: its executable is `<venv>/bin/<name>` next to `<venv>/pyvenv.cfg`,
/// and the whole venv (its packages and bundled binaries, such as semgrep-core) is read. Its interpreter lives under
/// the uv python directory, which gate_sandbox.home_read already grants. A Go or cargo binary is one file: only it.
fn tool_paths(tool: &Path) -> Result<Vec<PathBuf>, String> {
    let resolved = fs::canonicalize(tool)
        .map_err(|e| format!("tool {} can't be resolved ({e})", tool.display()))?;
    let mut paths = vec![tool.to_path_buf(), resolved.clone()];
    if let (Some(bin), Some(venv)) = (resolved.parent(), resolved.parent().and_then(Path::parent)) {
        if bin.file_name().is_some_and(|name| name == "bin") && venv.join("pyvenv.cfg").is_file() {
            paths.push(venv.to_path_buf());
        }
    }
    Ok(paths)
}

fn text(map: &Map<String, Value>, key: &str, what: &str) -> Result<String, String> {
    map.get(key)
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| format!("{what}.{key} must be a string"))
}

fn strings(map: &Map<String, Value>, key: &str, what: &str) -> Result<Vec<String>, String> {
    map.get(key)
        .and_then(Value::as_array)
        .and_then(|items| items.iter().map(|v| v.as_str().map(str::to_string)).collect())
        .ok_or_else(|| format!("{what}.{key} must be a list of strings"))
}

fn ints(map: &Map<String, Value>, key: &str, what: &str) -> Result<Vec<i32>, String> {
    map.get(key)
        .and_then(Value::as_array)
        .and_then(|items| items.iter().map(|v| v.as_i64().and_then(|n| i32::try_from(n).ok())).collect())
        .ok_or_else(|| format!("{what}.{key} must be a list of integers"))
}

fn pairs(map: &Map<String, Value>, key: &str, what: &str) -> Result<Vec<(String, String)>, String> {
    let object = map
        .get(key)
        .and_then(Value::as_object)
        .ok_or_else(|| format!("{what}.{key} must be an object of strings"))?;
    object
        .iter()
        .map(|(name, v)| {
            v.as_str()
                .map(|value| (name.clone(), value.to_string()))
                .ok_or_else(|| format!("{what}.{key}.{name} must be a string"))
        })
        .collect()
}

fn positive(map: &Map<String, Value>, key: &str, what: &str) -> Result<u64, String> {
    map.get(key)
        .and_then(Value::as_u64)
        .filter(|n| *n > 0)
        .ok_or_else(|| format!("{what}.{key} must be a positive integer"))
}
