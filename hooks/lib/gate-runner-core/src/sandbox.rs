//! The sandbox layer of the shared runner: a command runs inside bwrap, with the argv `qg_common.sandboxArgv` builds (the
//! same flags in the same order, so one policy gives one command line in Python and here). A caller asks for it through
//! `run_sandboxed`; every other caller keeps the plain runner (runner.rs). The values come from the caller's Settings
//! (`gate_sandbox` in config/home.json, merged with config/local.json) and Policy. Only what Python also fixes in code is
//! fixed here: where the launcher sits inside the sandbox, the system paths it grants, and the installed launcher's place.

use crate::bwrap_status::{with_status_argv, BwrapStatus};
use crate::config_values;
use crate::runner::{place_fd, Descriptor, Invocation, Output, ProcessRunner, RunError, Runner};
use crate::seccomp::{self, allowed_family_names, denied_names, denied_names_for, with_seccomp_argv, write_program_file};
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::convert::Infallible;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::fmt::Write as _;
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

/// Where the staged Landlock launcher is bound inside the sandbox (`qg_common.sandboxArgv`, launcherPath).
const LAUNCHER_IN_SANDBOX: &str = "/tmp/.claude-home-gate-sandbox";
/// System paths the Landlock launcher grants read-only (`qg_common.sandboxArgv`, systemRead). The sandbox shows them without
/// a mount of their own.
pub const SYSTEM_READ: [&str; 7] = ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/proc"];
/// The installed launcher, under the home (`qg_common.pinnedLauncher`).
const INSTALLED_LAUNCHER: &str = ".local/libexec/claude-home/gate-sandbox";
/// No new user namespace inside (`qg_common.USERNS_LIMIT`): bwrap sets the kernel's limit, or fails and starts nothing. Fixed
/// here, not a setting, so no configuration turns it off. bwrap accepts the second option only together with the first.
const USERNS_LIMIT: [&str; 2] = ["--unshare-user", "--disable-userns"];
/// The other options that cut the command off, after `USERNS_LIMIT` on the line (`qg_common.sandboxArgv`).
const ISOLATION: [&str; 5] = ["--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--clearenv"];
/// The descriptor bwrap reads the seccomp filter from (`--seccomp 3`); the runner places the filter file there.
const SECCOMP_FD: i32 = 3;
/// The descriptor bwrap writes its report to (`--json-status-fd 4`, `BwrapStatus`).
const STATUS_FD: i32 = 4;

static STAGE_COUNT: AtomicU64 = AtomicU64::new(0);

/// The `gate_sandbox` values one sandboxed run reads (`qg_common.sandboxArgv` and its callers' settings).
#[derive(Clone, Debug)]
pub struct Settings {
    /// `gate_sandbox.bwrap_path`: an absolute path, never looked up on PATH.
    pub bwrap_path: String,
    /// `gate_sandbox.landlock_launcher_sha256`: empty turns the Landlock layer off.
    pub landlock_launcher_sha256: String,
    /// `gate_sandbox.hide`: directories replaced by an empty tmpfs.
    pub hide: Vec<String>,
    /// `gate_sandbox.home_read`: home paths read-only in the sandbox.
    pub home_read: Vec<String>,
    /// `gate_sandbox.home_write`: home paths writable in the sandbox.
    pub home_write: Vec<String>,
    /// `gate_sandbox.hide_inside`: entries inside every root the command reads or writes, hidden.
    pub hide_inside: Vec<String>,
    /// `gate_sandbox.protect`: entries inside every writable root that stay read-only.
    pub protect: Vec<String>,
    /// `gate_sandbox.env_set`: variables every sandboxed command gets.
    pub env_set: Vec<(String, String)>,
    /// `gate_sandbox.probe_timeout_seconds`: the deadline of the bwrap probe.
    pub probe_timeout: Duration,
    /// `gate_sandbox.not_started_exit_codes`: with a non-zero exit, these mean the program never started.
    pub not_started_exit_codes: Vec<i32>,
    /// `gate_sandbox.not_started_patterns`: stderr text that means bwrap could not start the program.
    pub not_started_patterns: Vec<String>,
    /// `gate_sandbox.seccomp_denied_syscalls`: the syscall names the sandboxed command may not make (seccomp.rs). The
    /// filter is always applied; an empty list denies no syscall by name but still kills a foreign architecture and x32.
    pub seccomp_denied: Vec<String>,
    /// `gate_sandbox.seccomp_allowed_socket_families`: the only families the sandboxed command may make a socket of. An
    /// empty list allows none.
    pub seccomp_families: Vec<String>,
}

/// The `gate_sandbox` section as the sandbox layer reads it: the one reader of every gate crate. An empty
/// `landlock_launcher_sha256` turns that layer off; every other value must be present.
///
/// # Errors
///
/// The section is not an object, or a value is missing, has the wrong type or (`bwrap_path`) is empty.
pub fn settings_from_section(section: &Value) -> Result<Settings, String> {
    let map = section.as_object().ok_or("gate_sandbox must be a JSON object")?;
    let [hide, home_read, home_write, hide_inside, protect, not_started_patterns] =
        string_lists(map, ["hide", "home_read", "home_write", "hide_inside", "protect", "not_started_patterns"])?;
    Ok(Settings {
        bwrap_path: configured_bwrap(map)?,
        landlock_launcher_sha256: config_values::text(map, "gate_sandbox.landlock_launcher_sha256")?.to_string(),
        hide,
        home_read,
        home_write,
        hide_inside,
        protect,
        env_set: env_set(map)?,
        probe_timeout: Duration::from_secs(config_values::whole(map, "gate_sandbox.probe_timeout_seconds", 1, None)?),
        not_started_exit_codes: not_started_exit_codes(map)?,
        not_started_patterns,
        seccomp_denied: denied_names(map)?,
        seccomp_families: allowed_family_names(map)?,
    })
}

/// The `gate_sandbox` values the start of a finished bwrap line reads (`exec_with_filter`). No more than these: the start
/// runs in a cleared environment, where a value that needs HOME can't be read.
#[derive(Clone, Debug)]
pub struct StartSettings {
    /// `gate_sandbox.bwrap_path`: the only program that is started.
    pub bwrap_path: String,
    /// `Settings::seccomp_denied`, of the gates or of the path that starts.
    pub seccomp_denied: Vec<String>,
    /// `Settings::seccomp_families`.
    pub seccomp_families: Vec<String>,
}

/// The start's values of the `gate_sandbox` section, for the gates or for another path that shares their filter with
/// differences of its own.
///
/// # Errors
///
/// The section is not an object, one of the values is missing or malformed, or it doesn't name the path's differences properly.
pub fn start_settings(section: &Value, path: Option<&str>) -> Result<StartSettings, String> {
    let map = section.as_object().ok_or("gate_sandbox must be a JSON object")?;
    Ok(StartSettings {
        bwrap_path: configured_bwrap(map)?,
        seccomp_denied: path.map_or_else(|| denied_names(map), |path| denied_names_for(map, path))?,
        seccomp_families: allowed_family_names(map)?,
    })
}

fn configured_bwrap(section: &Map<String, Value>) -> Result<String, String> {
    match config_values::text(section, "gate_sandbox.bwrap_path")? {
        "" => Err("gate_sandbox.bwrap_path must be a non-empty string".to_string()),
        path => Ok(path.to_string()),
    }
}

/// The lists of strings the section holds under `names`, in their order.
fn string_lists<const N: usize>(section: &Map<String, Value>, names: [&str; N]) -> Result<[Vec<String>; N], String> {
    let mut lists = [const { Vec::new() }; N];
    for (list, name) in lists.iter_mut().zip(names) {
        *list = config_values::strings(section, &format!("gate_sandbox.{name}"))?;
    }
    Ok(lists)
}

/// `gate_sandbox.env_set`: the variables every sandboxed command gets. `$HOME` in a value is the person's home, resolved
/// here: a gate gives its command another HOME, where the value would name something else (config/homeconfig.py
/// `HOME_VALUES` does the same for the readers in Python).
///
/// # Errors
///
/// The value is not an object of strings, or one names `$HOME` and HOME is not set to an absolute path.
pub fn env_set(section: &Map<String, Value>) -> Result<Vec<(String, String)>, String> {
    let entries = config_values::object(section, "gate_sandbox.env_set")?;
    entries
        .keys()
        .map(|name| {
            let path = format!("gate_sandbox.env_set.{name}");
            let home = || account_home().map_err(|_| format!("{path} names $HOME, but HOME is unset or not an absolute path"));
            Ok((name.clone(), home_resolved(config_values::text(entries, &path)?, home)?))
        })
        .collect()
}

/// `value` with each `$HOME` and `${HOME}` replaced by `home()`, which is asked only when there is one.
fn home_resolved(value: &str, home: impl Fn() -> Result<PathBuf, String>) -> Result<String, String> {
    let mut out = String::new();
    let mut rest = value;
    while let Some(at) = rest.find('$') {
        out.push_str(&rest[..at]);
        rest = &rest[at..];
        if let Some(after) = after_home(rest) {
            out.push_str(&home()?.display().to_string());
            rest = after;
        } else {
            out.push('$');
            rest = &rest[1..];
        }
    }
    out.push_str(rest);
    Ok(out)
}

/// What follows `$HOME` or `${HOME}` at the start of `text`; None when `text` starts with neither (`$HOMEPAGE`).
fn after_home(text: &str) -> Option<&str> {
    text.strip_prefix("${HOME}").or_else(|| {
        text.strip_prefix("$HOME").filter(|after| !after.starts_with(|next: char| next.is_alphanumeric() || next == '_'))
    })
}

fn not_started_exit_codes(section: &Map<String, Value>) -> Result<Vec<i32>, String> {
    let path = "gate_sandbox.not_started_exit_codes";
    config_values::list(section, path)?
        .iter()
        .map(|item| item.as_i64().and_then(|n| i32::try_from(n).ok()))
        .collect::<Option<Vec<i32>>>()
        .ok_or_else(|| format!("{path} must be a list of integers"))
}

/// The paths a tool needs to start: the executable as configured, and the file it resolves to (a link into its install).
/// A uv tool is a venv written by `uv tool install`: its executable is `<venv>/bin/<name>` next to `<venv>/pyvenv.cfg`,
/// and the whole venv (its packages and bundled binaries, such as semgrep-core) is read. A Go or cargo binary is one
/// file: only it.
///
/// # Errors
///
/// The executable can't be resolved.
pub fn tool_paths(tool: &Path) -> Result<Vec<PathBuf>, String> {
    let resolved = fs::canonicalize(tool).map_err(|e| format!("tool {} can't be resolved ({e})", tool.display()))?;
    let mut paths = vec![tool.to_path_buf(), resolved.clone()];
    if let (Some(bin), Some(venv)) = (resolved.parent(), resolved.parent().and_then(Path::parent)) {
        if bin.file_name().is_some_and(|name| name == "bin") && venv.join("pyvenv.cfg").is_file() {
            paths.push(venv.to_path_buf());
        }
    }
    Ok(paths)
}

/// What one call may touch: the arguments Python's sandboxArgv takes besides the settings (runCommand's writable,
/// readable, protect and tmpDir).
#[derive(Clone, Debug, Default)]
pub struct Policy {
    /// Roots the command may write (bound read-write).
    pub writable: Vec<PathBuf>,
    /// Roots the command may read (bound read-only).
    pub readable: Vec<PathBuf>,
    /// Entries read-only inside every writable root, on top of settings.protect.
    pub protect: Vec<String>,
    /// The command's /tmp, a directory bound read-write; None gives an empty tmpfs.
    pub tmp_dir: Option<PathBuf>,
    /// Pass the dedicated `--list-root` Landlock grant to the launcher; it grants only ReadDir on `/`.
    pub list_root_only: bool,
}

/// Why `bwrap_path` can't be the sandbox, or None (`qg_common.bwrapProblem`): an absolute path to a file with an execute bit.
/// Only the mode bits are checked, not the effective user's access.
#[must_use]
pub fn bwrap_problem(path: &str) -> Option<String> {
    if !Path::new(path).is_absolute() {
        return Some(format!("gate_sandbox bwrap_path {path:?} is not an absolute path"));
    }
    match fs::metadata(path) {
        Ok(meta) if meta.is_file() && meta.permissions().mode() & 0o111 != 0 => None,
        _ => Some(format!("gate_sandbox bwrap_path {path} is not an executable file")),
    }
}

/// The bwrap command line for `program` (its argv) in `cwd` with the caller's `env` (`qg_common.sandboxArgv`). The
/// first element is `bwrap_path`. Mount order matters, later mounts cover earlier ones: the read-only root, then /tmp,
/// the hide paths and $HOME as empty tmpfs, the empty parent directories and configured home paths, the readable then
/// the writable roots, the protected entries inside each writable root, and last the `hide_inside` entries inside
/// every root. `outer` is the caller's environment for the `env_pass` names (the Invocation's `inherit_env`, already
/// looked up); it, then HOME, the `env_set` values and `env` reach the command through --setenv. `launcher`, when given,
/// is the staged Landlock launcher.
#[allow(clippy::too_many_arguments)]
pub fn bwrap_argv(
    program: &[String],
    cwd: &Path,
    env: &[(String, String)],
    policy: &Policy,
    settings: &Settings,
    home: &Path,
    outer: &[(String, String)],
    launcher: Option<&Path>,
) -> Vec<String> {
    let mut args = vec![settings.bwrap_path.clone()];
    args.extend(["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"].map(String::from));
    match &policy.tmp_dir {
        Some(tmp) => args.extend(["--bind".to_string(), s(normal(tmp)), "/tmp".to_string()]),
        None => args.extend(["--tmpfs", "/tmp"].map(String::from)),
    }
    for path in &settings.hide {
        if Path::new(path).is_dir() {
            args.extend(["--tmpfs".to_string(), path.clone()]);
        }
    }
    let home = normal(home);
    args.extend(["--tmpfs".to_string(), s(&home)]);
    let home_read: Vec<PathBuf> = settings.home_read.iter().map(|raw| expand(&home, raw)).collect();
    let home_write: Vec<PathBuf> = settings.home_write.iter().map(|raw| expand(&home, raw)).collect();
    let readable = roots(&policy.readable);
    let writable = roots(&policy.writable);
    // A configured home_read directory is already mounted at its original path. Mounting a scanner path beneath it
    // again is redundant and can fail for a symlinked executable (for example ~/.local/bin/semgrep).
    let separately_readable: Vec<&PathBuf> = readable
        .iter()
        .filter(|path| !home_read.iter().any(|root| path.starts_with(root)))
        .collect();
    let mounts = home_read
        .iter()
        .chain(&home_write)
        .chain(separately_readable.iter().copied())
        .chain(&writable)
        .filter(|path| path.exists());
    for path in home_mount_parents(&home, mounts) {
        args.extend(["--dir".to_string(), s(path)]);
    }
    for path in home_read.iter().filter(|p| p.exists()) {
        args.extend(["--ro-bind".to_string(), s(path), s(path)]);
    }
    for path in home_write.iter().filter(|p| p.exists()) {
        args.extend(["--bind".to_string(), s(path), s(path)]);
    }
    for path in separately_readable.into_iter().filter(|p| p.exists()) {
        args.extend(["--ro-bind".to_string(), s(path), s(path)]);
    }
    for path in writable.iter().filter(|p| p.exists()) {
        args.extend(["--bind".to_string(), s(path), s(path)]);
    }
    for root in &writable {
        for entry in settings.protect.iter().chain(policy.protect.iter()) {
            let inner = root.join(entry);
            if inner.symlink_metadata().is_ok() {
                args.extend(["--ro-bind".to_string(), s(&inner), s(&inner)]);
            }
        }
    }
    for root in readable.iter().chain(writable.iter()) {
        for entry in &settings.hide_inside {
            let inner = root.join(entry);
            if inner.is_dir() {
                args.extend(["--tmpfs".to_string(), s(&inner), "--remount-ro".to_string(), s(&inner)]);
            } else if inner.symlink_metadata().is_ok() {
                args.extend(["--ro-bind".to_string(), "/dev/null".to_string(), s(&inner)]);
            }
        }
    }
    // A broad readable or writable root is mounted after `hide`, so re-hide any configured hidden directory nested
    // inside such a grant. More-specific grants beneath a broad hidden root keep their explicit access.
    for hidden in &settings.hide {
        let path = normal(Path::new(hidden));
        if Path::new(hidden).is_dir()
            && readable.iter().chain(writable.iter()).any(|root| path.starts_with(root) && path != *root)
        {
            args.extend(["--tmpfs".to_string(), s(path)]);
        }
    }
    args.extend(USERNS_LIMIT.into_iter().chain(ISOLATION).map(String::from));
    let mut values: Vec<(String, String)> = outer.to_vec();
    set_value(&mut values, "HOME", s(&home));
    for (name, value) in &settings.env_set {
        set_value(&mut values, name, value.clone());
    }
    for (name, value) in env {
        set_value(&mut values, name, value.clone());
    }
    for (name, value) in values {
        args.extend(["--setenv".to_string(), name, value]);
    }
    let mut command: Vec<String> = program.to_vec();
    if let Some(launcher) = launcher {
        args.extend(["--ro-bind".to_string(), s(launcher), LAUNCHER_IN_SANDBOX.to_string()]);
        // Grants name the paths as the mounted view has them; the launcher resolves aliases itself.
        let mut grants = vec![LAUNCHER_IN_SANDBOX.to_string()];
        for path in SYSTEM_READ.iter().map(PathBuf::from).filter(|p| p.exists()) {
            grants.extend(["--ro".to_string(), s(path)]);
        }
        for path in readable
            .iter()
            .filter(|path| !home_read.iter().any(|root| path.starts_with(root)))
            .chain(home_read.iter())
            .filter(|p| p.exists())
        {
            grants.extend(["--mounted-ro".to_string(), s(path)]);
        }
        for path in writable.iter().chain(home_write.iter()).filter(|p| p.exists()) {
            grants.extend(["--rw".to_string(), s(path)]);
        }
        grants.extend(["--rw", "/tmp", "--rw", "/dev"].map(String::from));
        if policy.list_root_only {
            grants.push("--list-root".into());
        }
        grants.push("--".into());
        grants.extend(program.iter().cloned());
        command = grants;
    }
    args.extend(["--chdir".to_string(), s(normal(cwd)), "--".to_string()]);
    args.extend(command);
    args
}

/// Runs `invocation` in the sandbox built from `settings` and `policy` (`qg_common.runCommand`'s sandbox). Before the
/// command starts: `bwrap_path` must be an executable file, bwrap must start an empty command (checkSandbox), and a
/// pinned launcher must match its pin (pinnedLauncher). Every failure is an error; nothing runs without the sandbox.
/// The command runs through `runner` as bwrap's child, with bwrap's own environment cleared to PATH. Only a run whose end
/// bwrap reported (`BwrapStatus`) has a result, as in Python (runOutcome): a bwrap that fails before it starts the command is
/// an error whatever it prints. A failed start of the program (not-started codes or patterns) is an error too, with the text
/// "didn't start": the mutation scan takes that one for an invalid mutant, never an error of the sandbox.
///
/// # Errors
///
/// Returns `RunError::Start` when `bwrap_path` is not an executable file, HOME is not an absolute path, the invocation
/// has no working directory, the seccomp filter, the report's file or the launcher can't be prepared, the bwrap probe fails,
/// the program didn't start (not-started codes or patterns), or bwrap didn't report the command's end. Otherwise the runner's own errors (`Timeout`, `Input`,
/// `Killed`, `Start`).
pub fn run_sandboxed(
    runner: &dyn Runner,
    invocation: &Invocation,
    input: Option<&[u8]>,
    settings: &Settings,
    policy: &Policy,
) -> Result<Output, RunError> {
    run_sandboxed_keeping(runner, invocation, input, settings, policy).map_err(|unfinished| unfinished.error)
}

/// A sandboxed run with no result: the error `run_sandboxed` gives, and the output of the bwrap run when one ended
/// (a program that didn't start, or a run whose end bwrap did not report; None for every error before or of the run).
#[derive(Debug)]
pub struct Unfinished {
    pub error: RunError,
    pub output: Option<Output>,
}

impl From<RunError> for Unfinished {
    fn from(error: RunError) -> Unfinished {
        Unfinished { error, output: None }
    }
}

/// `run_sandboxed`, whose error keeps the output of a bwrap run that ended without a result, so a caller can keep its
/// diagnostics. The verdicts are the same: only the error carries more.
///
/// # Errors
///
/// As `run_sandboxed`, in `Unfinished::error`.
pub fn run_sandboxed_keeping(
    runner: &dyn Runner,
    invocation: &Invocation,
    input: Option<&[u8]>,
    settings: &Settings,
    policy: &Policy,
) -> Result<Output, Unfinished> {
    if let Some(problem) = bwrap_problem(&settings.bwrap_path) {
        return Err(RunError::Start(problem).into());
    }
    let home = account_home().map_err(RunError::Start)?;
    let cwd = invocation
        .working_dir
        .clone()
        .ok_or_else(|| RunError::Start("a sandboxed command needs a working directory".to_string()))?;
    let descriptor = filter_file(&settings.seccomp_denied, &settings.seccomp_families).map_err(RunError::Start)?;
    probe(settings, &home, invocation.spawn_retries, &descriptor).map_err(RunError::Start)?;
    let staged = stage_launcher(settings, &home).map_err(RunError::Start)?;
    let outer: Vec<(String, String)> = invocation
        .inherit_env
        .iter()
        .filter_map(|name| env::var(name).ok().map(|value| (name.clone(), value)))
        .collect();
    let mut program = vec![s(&invocation.program)];
    program.extend(invocation.args.iter().cloned());
    let args = bwrap_argv(
        &program,
        &cwd,
        &invocation.env,
        policy,
        settings,
        &home,
        &outer,
        staged.as_ref().map(StagedLauncher::path),
    );
    let status = BwrapStatus::create(&descriptor_dir())
        .map_err(|error| RunError::Start(format!("cannot make the file for bwrap's report ({error})")))?;
    let command = bwrap_invocation(
        with_seccomp_argv(with_status_argv(args, STATUS_FD), SECCOMP_FD),
        invocation.timeout,
        invocation.spawn_retries,
        invocation.stdout_file.clone(),
    );
    let filter = Descriptor { file: &descriptor, number: SECCOMP_FD };
    let output = runner.run_with_descriptors(&command, input, &[filter, Descriptor { file: status.file(), number: STATUS_FD }])?;
    judged(output, status.command_ended(), &invocation.program, settings)
}

/// The output of a bwrap that ended, or why it is no result of `program` (with that output); `ended`: bwrap reported
/// the program's end.
fn judged(output: Output, ended: bool, program: &Path, settings: &Settings) -> Result<Output, Unfinished> {
    let not_started = settings.not_started_exit_codes.contains(&output.exit_code)
        || settings.not_started_patterns.iter().any(|pattern| output.stderr.contains(pattern.as_str()));
    let problem = if output.exit_code != 0 && not_started {
        format!("{} didn't start (exit {}): {}", program.display(), output.exit_code, tail(&output.stderr))
    } else if !ended {
        format!(
            "the sandbox failed: bwrap did not report that {} ran to its end (exit {}): {}",
            program.display(),
            output.exit_code,
            tail(&output.stderr)
        )
    } else {
        return Ok(output);
    };
    Err(Unfinished { error: RunError::Start(problem), output: Some(output) })
}

/// The home directory whose content the sandbox hides: HOME.
///
/// # Errors
///
/// HOME is not set to an absolute path.
pub fn account_home() -> Result<PathBuf, String> {
    env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|home| home.is_absolute())
        .ok_or_else(|| "HOME is not set to an absolute path".to_string())
}

/// Both the filter and the status are private descriptors. Only unlinked_file creates their files.
fn descriptor_dir() -> PathBuf {
    // nosemgrep: temp-dir — unlinked_file uses exclusive creation, mode 0600 and removes the name before use.
    env::temp_dir()
}

/// The configured seccomp filter on a descriptor. Its file is unlinked as soon as it is written: the descriptor is all
/// that exists.
fn filter_file(denied: &[String], families: &[String]) -> Result<File, String> {
    let filter = seccomp::filter(denied, families)?;
    write_program_file(&descriptor_dir(), &filter).map_err(|error| format!("cannot write the seccomp filter ({error})"))
}

/// Replaces this process with the bwrap command line `line` (built by `qg_common.sandboxArgv`, or by
/// `driver/opencode_sandbox.py` for the `OpenCode` builder) with the seccomp filter of `settings` added: how the sandboxes
/// Python starts get the filter `run_sandboxed` applies. An exec, not a child, so the process
/// id, its group, the environment, the streams and the caller's descriptors are bwrap's. The filter keeps the free
/// descriptor number it was opened on, so it never replaces one of the caller's. Only `bwrap_path`, spelled as configured,
/// is started.
///
/// # Errors
///
/// Returns only on failure: `line` doesn't start with `bwrap_path`, `bwrap_path` is not an executable file, the filter
/// can't be built or put on a descriptor, or bwrap can't be started. Nothing has run then.
pub fn exec_with_filter(line: Vec<String>, settings: &StartSettings) -> Result<Infallible, String> {
    let bwrap = &settings.bwrap_path;
    if line.first() != Some(bwrap) {
        return Err(format!("only gate_sandbox bwrap_path {bwrap} may be started, not {:?}", line.first()));
    }
    if let Some(problem) = bwrap_problem(bwrap) {
        return Err(problem);
    }
    let descriptor = filter_file(&settings.seccomp_denied, &settings.seccomp_families)?;
    let number = descriptor.as_raw_fd();
    place_fd(number, number).map_err(|error| format!("cannot hand over the seccomp filter ({error})"))?;
    let error = Command::new(bwrap).args(&with_seccomp_argv(line, number)[1..]).exec();
    Err(format!("cannot start {bwrap} ({error})"))
}

/// The bwrap process itself: its full command line (args[0] is bwrap), the optional deadline, PATH only in its environment.
fn bwrap_invocation(args: Vec<String>, timeout: Option<Duration>, spawn_retries: u32, stdout_file: Option<PathBuf>) -> Invocation {
    let mut args = args.into_iter();
    let program = args.next().unwrap_or_default();
    Invocation {
        program: PathBuf::from(program),
        args: args.collect(),
        env: vec![],
        timeout,
        inherit_env: vec!["PATH".to_string()],
        spawn_retries,
        working_dir: None,
        stdout_file,
    }
}

/// checkSandbox: an empty command in the sandbox must start, or bwrap cannot be the sandbox (no namespaces, say). The
/// probe runs under the same seccomp filter as the command, so a filter bwrap cannot load also fails here.
fn probe(settings: &Settings, home: &Path, spawn_retries: u32, filter: &File) -> Result<(), String> {
    let args = bwrap_argv(&["true".to_string()], Path::new("/"), &[], &Policy::default(), settings, home, &[], None);
    let probe = bwrap_invocation(with_seccomp_argv(args, SECCOMP_FD), Some(settings.probe_timeout), spawn_retries, None);
    match ProcessRunner.run_with_descriptors(&probe, None, &[Descriptor { file: filter, number: SECCOMP_FD }]) {
        Ok(out) if out.exit_code == 0 => Ok(()),
        Ok(out) => Err(format!("bwrap unavailable: {}", tail(&out.stderr))),
        Err(error) => Err(format!("bwrap unavailable: {error:?}")),
    }
}

/// A copy of the pinned launcher, read-only and outside the checkout; its directory is removed when dropped.
pub struct StagedLauncher {
    dir: PathBuf,
    path: PathBuf,
}

impl StagedLauncher {
    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for StagedLauncher {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

/// The staged launcher when `landlock_launcher_sha256` pins one, None when the pin is empty (the layer is off). The
/// installed image must match the pin before it is copied (`qg_common.pinnedLauncher`).
///
/// # Errors
///
/// Returns an error when the pin is not a lowercase SHA-256, the installed launcher can't be read or doesn't match the
/// pin, or the staged copy can't be created or written.
pub fn stage_launcher(settings: &Settings, home: &Path) -> Result<Option<StagedLauncher>, String> {
    let pin = settings.landlock_launcher_sha256.as_str();
    if pin.is_empty() {
        return Ok(None);
    }
    if pin.len() != 64 || !pin.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        return Err("gate_sandbox landlock_launcher_sha256 must be a lowercase SHA-256".to_string());
    }
    let image = fs::read(home.join(INSTALLED_LAUNCHER))
        .map_err(|error| format!("cannot stage Gate Landlock launcher: {error}"))?;
    let mut digest = String::new();
    for byte in &Sha256::digest(&image) {
        // Writing to a String never fails.
        let _ = write!(digest, "{byte:02x}");
    }
    if digest != pin {
        return Err("Gate Landlock launcher SHA-256 does not match the configured pin".to_string());
    }
    let n = STAGE_COUNT.fetch_add(1, Ordering::Relaxed);
    // nosemgrep: temp-dir — create a unique private staging directory atomically.
    let dir = env::temp_dir().join(format!("gate-landlock-image-{}-{n}", std::process::id()));
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&dir)
        .map_err(|error| format!("cannot stage Gate Landlock launcher: {error}"))?;
    let staged = StagedLauncher { path: dir.join("gate-sandbox"), dir };
    let written = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&staged.path)
        .and_then(|mut file| file.write_all(&image))
        .and_then(|()| fs::set_permissions(&staged.path, fs::Permissions::from_mode(0o500)));
    written.map_err(|error| format!("cannot stage Gate Landlock launcher: {error}"))?;
    Ok(Some(staged))
}

/// Path as a string (argv text).
fn s(path: impl AsRef<Path>) -> String {
    path.as_ref().to_string_lossy().into_owned()
}

/// The absolute, folded form of a path (Python's abspath: . and .. removed, no symlink resolved).
fn normal(path: impl AsRef<Path>) -> PathBuf {
    let path = path.as_ref();
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        env::current_dir().unwrap_or_else(|_| PathBuf::from("/")).join(path)
    };
    let mut out = PathBuf::new();
    for part in absolute.components() {
        match part {
            Component::RootDir => out.push("/"),
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(name) => out.push(name),
            Component::CurDir | Component::Prefix(_) => {}
        }
    }
    if out.as_os_str().is_empty() {
        out.push("/");
    }
    out
}

/// A settings path: a leading ~ is the home (Python's `full()`), then normal.
#[must_use]
pub fn expand(home: &Path, raw: &str) -> PathBuf {
    match raw.strip_prefix('~') {
        Some(rest) => normal(home.join(rest.trim_start_matches('/'))),
        None => normal(raw),
    }
}

/// The non-empty policy roots, folded (Python skips an empty path).
fn roots(paths: &[PathBuf]) -> Vec<PathBuf> {
    paths.iter().filter(|p| !p.as_os_str().is_empty()).map(normal).collect()
}

/// Parent directories for bind destinations inside HOME. `$HOME` is a fresh tmpfs when these mounts are applied, so
/// host directories below it no longer exist as destinations. Create only the parents needed by existing mounts.
fn home_mount_parents<'a>(home: &Path, mounts: impl Iterator<Item = &'a PathBuf>) -> Vec<PathBuf> {
    let mut parents = BTreeSet::new();
    for mount in mounts {
        let mount = normal(mount);
        if mount == home || !mount.starts_with(home) {
            continue;
        }
        let mut parent = mount.parent();
        while let Some(path) = parent.filter(|path| path.starts_with(home) && *path != home) {
            parents.insert(path.to_path_buf());
            parent = path.parent();
        }
    }
    parents.into_iter().collect()
}

/// Sets a variable the way a dict update does: an existing name keeps its place.
fn set_value(values: &mut Vec<(String, String)>, name: &str, value: String) {
    match values.iter_mut().find(|(existing, _)| existing == name) {
        Some(entry) => entry.1 = value,
        None => values.push((name.to_string(), value)),
    }
}

/// The last 500 bytes of a text, for an error message.
fn tail(text: &str) -> String {
    let start = text.len().saturating_sub(500);
    let start = (start..=text.len()).find(|i| text.is_char_boundary(*i)).unwrap_or(text.len());
    text[start..].trim().to_string()
}
