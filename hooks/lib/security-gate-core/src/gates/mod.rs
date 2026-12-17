//! One module per gate. Shared steps live here: calling a tool, checking an offline store, and
//! validating path arguments.

pub mod cargo_audit;
pub mod gitleaks;
pub mod input;
pub mod guarddog;
pub mod osv;
pub mod semgrep;

use crate::freshness::check_synced;
use crate::runner::{Invocation, Output, RunError};
use crate::sandbox::{scanner_policy, scanner_settings, Isolation, GIT};
use crate::skip::Missing;
use crate::validate;
use crate::Context;
use gate_runner_core::sandbox::run_sandboxed;
use std::path::PathBuf;

/// The temp directory name under the run's scratch directory, given to every tool as its temp directory.
const TOOL_TMP_DIR: &str = "tool-tmp";
/// The variables that name a tool's temp directory (POSIX TMPDIR, and TMP and TEMP for other programs).
const TEMP_VARS: [&str; 3] = ["TMPDIR", "TMP", "TEMP"];

/// Runs the configured tool `tool` (a config key of `security_gate.tools`) with the
/// configured environment allowlist and the gate's own variables, without a gate program deadline.
pub fn invoke(
    ctx: &Context,
    tool: &str,
    args: Vec<String>,
    env: Vec<(String, String)>,
) -> Result<Output, String> {
    invoke_with_input(ctx, tool, args, env, None)
}

/// As `invoke`, with `input` written to the tool's stdin when given.
pub fn invoke_with_input(
    ctx: &Context,
    tool: &str,
    args: Vec<String>,
    env: Vec<(String, String)>,
    input: Option<&[u8]>,
) -> Result<Output, String> {
    invoke_in(ctx, tool, args, env, input, None)
}

/// As `invoke_with_input`, in the working directory `dir` when given (the caller's otherwise).
pub fn invoke_in(
    ctx: &Context,
    tool: &str,
    args: Vec<String>,
    env: Vec<(String, String)>,
    input: Option<&[u8]>,
    dir: Option<PathBuf>,
) -> Result<Output, String> {
    invoke_to_file(ctx, tool, args, env, input, dir, None)
}

/// As `invoke_in`, with the tool's standard output written to `stdout_file` when given (see `Invocation`).
pub fn invoke_to_file(
    ctx: &Context,
    tool: &str,
    args: Vec<String>,
    env: Vec<(String, String)>,
    input: Option<&[u8]>,
    dir: Option<PathBuf>,
    stdout_file: Option<PathBuf>,
) -> Result<Output, String> {
    let program = ctx.config.tool(tool)?;
    // A tool writes its temporary files (semgrep-core writes to TMPDIR) and the sandbox's /tmp is read-only, so the
    // gate gives every tool its own temp directory inside this run's scratch directory: removed with the scratch
    // directory, never inherited from the caller.
    let tmp = ctx.scratch.join(TOOL_TMP_DIR);
    std::fs::create_dir_all(&tmp)
        .map_err(|e| format!("{tool} could not get its temp dir {} ({e})", tmp.display()))?;
    let mut env = env;
    for name in TEMP_VARS {
        if !env.iter().any(|(key, _)| key == name) {
            env.push((name.to_string(), tmp.display().to_string()));
        }
    }
    if tool == "semgrep" {
        // Semgrep creates settings.yml and semgrep.log under ~/.semgrep during startup, then stores scan metadata
        // there too. The scanner sandbox keeps HOME read-only, so redirect all user data into this run's writable temp.
        env.push(("XDG_CONFIG_HOME".into(), tmp.display().to_string()));
        env.push(("SEMGREP_SETTINGS_FILE".into(), tmp.join("settings.yml").display().to_string()));
        env.push(("SEMGREP_LOG_FILE".into(), tmp.join("semgrep.log").display().to_string()));
    }
    let invocation = Invocation {
        program,
        args,
        env,
        timeout: None,
        inherit_env: ctx.config.env_allowlist().to_vec(),
        spawn_retries: ctx.config.spawn_busy_retries_count(),
        working_dir: dir,
        stdout_file,
    };
    // Every scanner runs in the sandbox with its own policy (sandbox.rs); git, which only reads the repository's
    // objects, runs plain as before. A sandboxed run needs a working directory: the scratch directory when none is given.
    let result = match ctx.config.isolation() {
        Isolation::Sandboxed(settings) if tool != GIT => {
            let policy = scanner_policy(ctx.config, tool, ctx.scratch)?;
            let invocation = Invocation {
                working_dir: invocation.working_dir.clone().or_else(|| Some(ctx.scratch.to_path_buf())),
                ..invocation
            };
            run_sandboxed(ctx.runner, &invocation, input, &scanner_settings(settings), &policy)
        }
        _ => ctx.runner.run_with_input(&invocation, input),
    };
    result.map_err(|e| match e {
        RunError::Start(message) => format!("{tool} could not start: {message}"),
        RunError::Timeout => format!("{tool} timed out"),
        RunError::Killed => format!("{tool} was killed by a signal"),
        RunError::Input(message) => format!("{tool} got no complete input: {message}"),
    })
}

/// The store directory. With a freshness limit, its sync marker is checked against it; without one (empty in
/// freshness_hours) the store only has to exist as a directory. A missing store is an error either way.
pub fn fresh_store(ctx: &Context, store: &str, limit_name: &str) -> Result<PathBuf, String> {
    let path = ctx.config.store(store)?;
    match ctx.config.freshness(limit_name)? {
        Some(limit) => check_synced(&path, limit, ctx.clock)?,
        None if path.is_dir() => {}
        None => return Err(format!("store {} is not a directory", path.display())),
    }
    Ok(path)
}

/// Every path argument must be usable as a plain path (not an option).
pub fn plain_paths(what: &str, paths: &[PathBuf]) -> Result<(), String> {
    if paths.is_empty() {
        return Err(format!("no {what} given"));
    }
    for path in paths {
        validate::plain_arg(what, &path.display().to_string())?;
    }
    Ok(())
}

/// What a scan needs installed before it runs: an engine (a key of `security_gate.tools`) or a database (a key of
/// `security_gate.stores`). Rules are checked by the gate that has them (semgrep's rule paths, gitleaks' rules file).
pub enum Need {
    Engine(&'static str),
    Database(&'static str),
}

/// The needs that are not installed, as the skip's (kind, item) list. A broken setting is an error, not a missing item.
///
/// # Errors
///
/// A setting names no key of its table, or it is broken (see `Config::tool_absent` and `Config::store_absent`).
pub fn missing_items(ctx: &Context, needs: &[Need]) -> Result<Missing, String> {
    let mut missing = Vec::new();
    for need in needs {
        match need {
            Need::Engine(tool) => {
                if ctx.config.tool_absent(tool)? {
                    missing.push(("engine", ctx.config.tool_setting(tool)));
                }
            }
            Need::Database(store) => {
                if ctx.config.store_absent(store)? {
                    missing.push(("database", ctx.config.store_setting(store)));
                }
            }
        }
    }
    Ok(missing)
}

/// The single block exit code of a gate (its tool's flag, e.g. gitleaks --exit-code).
pub fn block_code(ctx: &Context, gate: &str) -> Result<i32, String> {
    match ctx.config.exit_codes(gate).block.as_slice() {
        [code] => Ok(*code),
        _ => Err(format!("{gate} needs exactly one configured block exit code")),
    }
}

/// The files named by one of `names` under each of `paths` (a file, or a directory tree walked in name order, never
/// through a link); a missing or unreadable path adds nothing (the gitleaks gate refuses such a path itself).
pub fn lockfiles_under(paths: &[PathBuf], names: &[String]) -> Vec<PathBuf> {
    let mut files = Vec::new();
    for path in paths {
        collect_files(path, &mut files);
    }
    files
        .into_iter()
        .filter(|file| {
            file.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| names.iter().any(|n| n == name))
        })
        .collect()
}

fn collect_files(path: &std::path::Path, out: &mut Vec<PathBuf>) {
    let Ok(meta) = std::fs::symlink_metadata(path) else {
        return;
    };
    if meta.file_type().is_file() {
        out.push(path.to_path_buf());
    } else if meta.file_type().is_dir() {
        let Ok(entries) = std::fs::read_dir(path) else {
            return;
        };
        let mut children: Vec<PathBuf> = entries.flatten().map(|entry| entry.path()).collect();
        children.sort();
        for child in &children {
            collect_files(child, out);
        }
    }
}
