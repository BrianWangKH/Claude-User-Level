//! The sandbox layer of the shared runner: a command runs inside bwrap, with the argv `qg_common.sandboxArgv` builds (the
//! same flags in the same order, so one policy gives one command line in Python and here). A caller asks for it through
//! `run_sandboxed`; every other caller keeps the plain runner (runner.rs). The values come from the caller's Settings
//! (`gate_sandbox` in config/home.json, merged with config/local.json) and Policy. Only what Python also fixes in code is
//! fixed here: where the launcher sits inside the sandbox, the system paths it grants, and the installed launcher's place.

use crate::runner::{Invocation, Output, ProcessRunner, RunError, Runner};
use crate::seccomp::{self, with_seccomp_argv, write_program_file};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::env;
use std::fs::{self, File, OpenOptions};
use std::fmt::Write as _;
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

/// Where the staged Landlock launcher is bound inside the sandbox (`qg_common.sandboxArgv`, launcherPath).
const LAUNCHER_IN_SANDBOX: &str = "/tmp/.claude-home-gate-sandbox";
/// System paths the Landlock launcher grants read-only (`qg_common.sandboxArgv`, systemRead).
const SYSTEM_READ: [&str; 7] = ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc", "/proc"];
/// The installed launcher, under the home (`qg_common.pinnedLauncher`).
const INSTALLED_LAUNCHER: &str = ".local/libexec/claude-home/gate-sandbox";
/// The descriptor bwrap reads the seccomp filter from (`--seccomp 3`); the runner places the filter file there.
const SECCOMP_FD: i32 = 3;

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
    /// filter is always applied; an empty list allows every syscall but still kills a foreign architecture and x32.
    pub seccomp_denied: Vec<String>,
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
    args.extend(["--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--clearenv"].map(String::from));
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
/// The command runs through `runner` as bwrap's child, with bwrap's own environment cleared to PATH. A failed start of
/// the program (not-started codes or patterns) is an error, as in Python (runOutcome / startFailed).
///
/// # Errors
///
/// Returns `RunError::Start` when `bwrap_path` is not an executable file, HOME is not an absolute path, the invocation
/// has no working directory, the seccomp filter or the launcher can't be prepared, the bwrap probe fails, or the
/// program didn't start (not-started codes or patterns). Otherwise the runner's own errors (`Timeout`, `Input`,
/// `Killed`, `Start`).
pub fn run_sandboxed(
    runner: &dyn Runner,
    invocation: &Invocation,
    input: Option<&[u8]>,
    settings: &Settings,
    policy: &Policy,
) -> Result<Output, RunError> {
    if let Some(problem) = bwrap_problem(&settings.bwrap_path) {
        return Err(RunError::Start(problem));
    }
    let home = env::var_os("HOME")
        .map(PathBuf::from)
        .filter(|home| home.is_absolute())
        .ok_or_else(|| RunError::Start("HOME is not set to an absolute path".to_string()))?;
    let cwd = invocation
        .working_dir
        .clone()
        .ok_or_else(|| RunError::Start("a sandboxed command needs a working directory".to_string()))?;
    let filter = seccomp::filter(&settings.seccomp_denied).map_err(RunError::Start)?;
    // The filter file is unlinked as soon as it is written: the descriptor is all that exists, closed when this returns.
    // nosemgrep: temp-dir — write_program_file uses create_new and unlinks the file before returning.
    let descriptor = write_program_file(&env::temp_dir(), &filter)
        .map_err(|error| RunError::Start(format!("cannot write the seccomp filter ({error})")))?;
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
    let command = bwrap_invocation(
        with_seccomp_argv(args, SECCOMP_FD),
        invocation.timeout,
        invocation.spawn_retries,
        invocation.stdout_file.clone(),
    );
    let output = runner.run_with_descriptor(&command, input, &descriptor, SECCOMP_FD)?;
    let not_started = settings.not_started_exit_codes.contains(&output.exit_code)
        || settings.not_started_patterns.iter().any(|pattern| output.stderr.contains(pattern.as_str()));
    if output.exit_code != 0 && not_started {
        return Err(RunError::Start(format!(
            "{} didn't start (exit {}): {}",
            invocation.program.display(),
            output.exit_code,
            tail(&output.stderr)
        )));
    }
    Ok(output)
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
    match ProcessRunner.run_with_descriptor(&probe, None, filter, SECCOMP_FD) {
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
fn expand(home: &Path, raw: &str) -> PathBuf {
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
