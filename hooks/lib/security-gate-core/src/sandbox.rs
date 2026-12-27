//! The sandbox of the security scanners. The layer that runs a command is gate-runner-core's sandbox.rs (bwrap, and the
//! pinned Landlock launcher when configured); this file says what each scanner is granted. A scanner reads only the copies the gate makes in its scratch directory (the scanned tree is
//! never given to it), its tool and the stores it reads, and writes only its scratch directory. No network.
//! Every path comes from config; nothing here names a location.

use crate::config::Config;
use gate_runner_core::sandbox::tool_paths;
use std::path::{Path, PathBuf};

pub use gate_runner_core::sandbox::{bwrap_argv, settings_from_section, Policy, Settings};

/// The config key of the git plumbing: a repository read, not a scanner, so it runs plain.
pub const GIT: &str = "git";

/// How the tools run: in the sandbox (the CLI, always: main.rs builds it with Config::from_sections), or plain. The
/// plain form is what library callers and the unit tests use (Config::from_section), like lint-gate's fake runner.
#[derive(Clone, Debug)]
pub enum Isolation {
    Sandboxed(Settings),
    Unsandboxed,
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
