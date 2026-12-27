//! The tool-call port. The real runner starts the program directly (no shell), in its own process
//! group, with a cleared environment (the caller's allowlisted variables plus the gate's own), and
//! an optional deadline for the whole call: a configured timeout kills the group, and the output
//! readers are bounded by the same deadline. Without a deadline the runner waits for the leader; if an orphaned
//! descendant keeps an output pipe open after that, it cleans up the invocation group and fails closed.

use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::io::{AsRawFd, RawFd};
use std::os::unix::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::thread;
use std::time::{Duration, Instant};

const SIGKILL: i32 = 9;
const ETXTBSY: i32 = 26;
/// How often the wait loop checks the child. A scheduling interval, not a user value.
const POLL_INTERVAL: Duration = Duration::from_millis(10);
/// Wait between retries of a spawn that failed with ETXTBSY. A scheduling interval, not a user value.
const BUSY_RETRY_WAIT: Duration = Duration::from_millis(10);
/// A completed tool must not leave a descendant holding one of its output pipes indefinitely.
const POST_EXIT_PIPE_GRACE: Duration = Duration::from_millis(250);

extern "C" {
    // libc's kill(2), dup2(2) and fcntl(2), declared here so the crate needs no libc dependency.
    fn kill(pid: i32, signal: i32) -> i32;
    fn dup2(old: i32, new: i32) -> i32;
    fn fcntl(fd: i32, cmd: i32, ...) -> i32;
}

const F_SETFD: i32 = 2;
const F_DUPFD_CLOEXEC: i32 = 1030;

#[derive(Clone, Debug)]
pub struct Invocation {
    pub program: PathBuf,
    pub args: Vec<String>,
    /// The gate's own variables, set on top of the inherited ones.
    pub env: Vec<(String, String)>,
    pub timeout: Option<Duration>,
    /// Caller variables copied into the cleared environment, by name (from config `env_allowlist`).
    pub inherit_env: Vec<String>,
    /// How many times a spawn failing with ETXTBSY is retried.
    pub spawn_retries: u32,
    /// The tool's working directory; None keeps the caller's. A tool may read files from its working
    /// directory (gitleaks reads `.gitleaksignore` there), so a caller can set a neutral one.
    pub working_dir: Option<PathBuf>,
    /// When given, the tool's standard output goes to this file byte for byte (created or truncated), and
    /// `Output.stdout` is empty. Blob contents and paths that aren't UTF-8 need it: `stdout` is lossy text.
    pub stdout_file: Option<PathBuf>,
}

#[derive(Clone, Debug)]
pub struct Output {
    pub exit_code: i32,
    pub stdout: String,
    pub stderr: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RunError {
    Start(String),
    Timeout,
    Killed,
    /// Writing the tool's standard input failed (for example the tool exited before reading all of it). The call
    /// is an error: the tool may not have seen the text it was asked to check.
    Input(String),
}

/// An open file that a tool gets as descriptor `number` in its process.
#[derive(Clone, Copy, Debug)]
pub struct Descriptor<'a> {
    pub file: &'a File,
    pub number: i32,
}

pub trait Runner {
    /// Runs the tool with no standard input (see [`Runner::run_with_input`]).
    ///
    /// # Errors
    ///
    /// Returns the errors of [`Runner::run_with_input`].
    fn run(&self, invocation: &Invocation) -> Result<Output, RunError> {
        self.run_with_input(invocation, None)
    }

    /// Runs the tool; `input`, when given, is written to its stdin (then closed).
    ///
    /// # Errors
    ///
    /// Returns `RunError::Start` when the tool can't be started or its output file can't be created, `Timeout` when
    /// it runs past the deadline, `Input` when the input can't be written, and `Killed` when a signal ends it.
    fn run_with_input(&self, invocation: &Invocation, input: Option<&[u8]>) -> Result<Output, RunError>;

    /// Runs the tool with each of `descriptors` open, at its start, under its number in the tool's process (the sandbox
    /// passes bwrap its seccomp filter and the file for its report this way). The caller keeps and closes its own copies.
    ///
    /// # Errors
    ///
    /// Returns `RunError::Start` when a descriptor can't be rewound, otherwise the errors of
    /// [`Runner::run_with_input`].
    fn run_with_descriptors(
        &self,
        invocation: &Invocation,
        input: Option<&[u8]>,
        descriptors: &[Descriptor],
    ) -> Result<Output, RunError>;
}

pub struct ProcessRunner;

impl Runner for ProcessRunner {
    fn run_with_input(&self, invocation: &Invocation, input: Option<&[u8]>) -> Result<Output, RunError> {
        Self::run_inherited(invocation, input, vec![])
    }

    fn run_with_descriptors(
        &self,
        invocation: &Invocation,
        input: Option<&[u8]>,
        descriptors: &[Descriptor],
    ) -> Result<Output, RunError> {
        // The child shares these open file descriptions, so a tool that reads a descriptor to its end (bwrap reading
        // the seccomp filter) leaves the offset there; the next run of the same descriptor must start at byte 0.
        for descriptor in descriptors {
            let mut rewind: &File = descriptor.file;
            rewind
                .seek(SeekFrom::Start(0))
                .map_err(|error| RunError::Start(format!("cannot rewind the inherited descriptor ({error})")))?;
        }
        Self::run_inherited(invocation, input, descriptors.iter().map(|d| (d.file.as_raw_fd(), d.number)).collect())
    }
}

impl ProcessRunner {
    /// The one spawn path. `inherited` holds descriptors (from, to): each is copied onto number `to` in the tool's process
    /// before exec, and the copy is not close-on-exec.
    fn run_inherited(
        invocation: &Invocation,
        input: Option<&[u8]>,
        mut inherited: Vec<(RawFd, i32)>,
    ) -> Result<Output, RunError> {
        let stdout = match &invocation.stdout_file {
            Some(path) => Stdio::from(
                File::create(path).map_err(|e| RunError::Start(format!("can't create {} ({e})", path.display())))?,
            ),
            None => Stdio::piped(),
        };
        let mut command = Command::new(&invocation.program);
        command
            .args(&invocation.args)
            .env_clear()
            .stdin(if input.is_some() { Stdio::piped() } else { Stdio::null() })
            .stdout(stdout)
            .stderr(Stdio::piped())
            .process_group(0);
        if let Some(dir) = &invocation.working_dir {
            command.current_dir(dir);
        }
        for name in &invocation.inherit_env {
            if let Some(value) = std::env::var_os(name) {
                command.env(name, value);
            }
        }
        for (key, value) in &invocation.env {
            command.env(key, value);
        }
        if !inherited.is_empty() {
            // nosemgrep: unsafe-usage — SAFETY: place_fds makes fd calls only, between fork and exec; each `from` stays open in the caller.
            unsafe {
                command.pre_exec(move || place_fds(&mut inherited));
            }
        }
        let mut child = spawn_retrying_busy(&mut command, invocation.spawn_retries)?;
        let group = child.id();
        let written = feed(child.stdin.take(), input);
        let deadline = invocation.timeout.map(|timeout| Instant::now() + timeout);
        let stdout = reader(child.stdout.take());
        let stderr = reader(child.stderr.take());

        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                        return Err(kill_and_reap(&mut child, group));
                    }
                    thread::sleep(POLL_INTERVAL);
                }
                Err(e) => {
                    let _ = kill_and_reap(&mut child, group);
                    return Err(RunError::Start(e.to_string()));
                }
            }
        };
        if let Some(written) = written {
            match receive_until(&written, deadline.or(Some(Instant::now() + POST_EXIT_PIPE_GRACE))) {
                Ok(Ok(())) => {}
                Ok(Err(message)) => {
                    kill_group(group);
                    return Err(RunError::Input(message));
                }
                Err(_) => {
                    kill_group(group);
                    return Err(if deadline.is_none() { RunError::Killed } else { RunError::Timeout });
                }
            }
        }
        let stdout = collect(&stdout, deadline.or(Some(Instant::now() + POST_EXIT_PIPE_GRACE)));
        let Some(stdout) = stdout else {
            // The leader has exited, so any remaining writer is an orphaned descendant. Its group
            // is private to this invocation; clean it up and fail closed instead of waiting forever.
            kill_group(group);
            return Err(if deadline.is_none() { RunError::Killed } else { RunError::Timeout });
        };
        let stderr = collect(&stderr, deadline.or(Some(Instant::now() + POST_EXIT_PIPE_GRACE)));
        let Some(stderr) = stderr else {
            kill_group(group);
            return Err(if deadline.is_none() { RunError::Killed } else { RunError::Timeout });
        };
        match status.code() {
            Some(exit_code) => Ok(Output {
                exit_code,
                stdout,
                stderr,
            }),
            None => Err(RunError::Killed),
        }
    }
}

/// Puts each `from` on its number `to` in the child before exec. A `to` may be the number another `from` has, so all are
/// first copied above every `to`. Allocates nothing: it runs between fork and exec.
fn place_fds(inherited: &mut [(RawFd, i32)]) -> std::io::Result<()> {
    let above = inherited.iter().map(|(_, to)| to + 1).max().unwrap_or(0);
    for (from, _) in inherited.iter_mut() {
        // nosemgrep: unsafe-usage — SAFETY: a plain fd call on a descriptor the caller holds open.
        let copy = unsafe { fcntl(*from, F_DUPFD_CLOEXEC, above) };
        if copy < 0 {
            return Err(std::io::Error::last_os_error());
        }
        *from = copy;
    }
    inherited.iter().try_for_each(|&(from, to)| place_fd(from, to))
}

/// Puts `from` on descriptor number `to` in the child before exec. dup2 leaves the copy without close-on-exec; when
/// `from` already is `to`, only close-on-exec is cleared.
pub(crate) fn place_fd(from: RawFd, to: i32) -> std::io::Result<()> {
    // nosemgrep: unsafe-usage — SAFETY: plain fd calls on descriptors the caller holds open.
    let ok = unsafe {
        if from == to {
            fcntl(from, F_SETFD, 0)
        } else {
            dup2(from, to)
        }
    };
    if ok < 0 {
        Err(std::io::Error::last_os_error())
    } else {
        Ok(())
    }
}

/// Kills the child's whole process group while the leader is still unreaped (so its pid cannot be
/// reused), then reaps the leader. Returns the timeout error the caller reports.
fn kill_and_reap(child: &mut Child, group: u32) -> RunError {
    kill_group(group);
    let _ = child.wait();
    RunError::Timeout
}

fn kill_group(group: u32) {
    // Linux pids are at most 2^22, so the id always fits an i32; an id that doesn't fit is not signalled.
    // After leader exit, any surviving member keeps this invocation's process-group id reserved.
    if let Ok(pid) = i32::try_from(group) {
        // nosemgrep: unsafe-usage — SAFETY: plain kill(2) on a process group this runner created; the leader is not yet reaped.
        unsafe {
            kill(-pid, SIGKILL);
        }
    }
}

/// Writes `input` to the child's stdin on its own thread and closes it, so a child that doesn't
/// read its input can't block the wait loop; the deadline's group kill ends a stuck write. The
/// write's result comes back on the returned channel; the caller turns an error into a run error.
fn feed(pipe: Option<ChildStdin>, input: Option<&[u8]>) -> Option<Receiver<Result<(), String>>> {
    let (mut pipe, bytes) = match (pipe, input) {
        (Some(pipe), Some(bytes)) => (pipe, bytes.to_vec()),
        _ => return None,
    };
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let result = pipe.write_all(&bytes).map_err(|e| format!("can't write the tool's input ({e})"));
        let _ = tx.send(result);
    });
    Some(rx)
}

fn reader<R: Read + Send + 'static>(pipe: Option<R>) -> Receiver<String> {
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut bytes = Vec::new();
        if let Some(mut pipe) = pipe {
            let _ = pipe.read_to_end(&mut bytes);
        }
        let _ = tx.send(String::from_utf8_lossy(&bytes).into_owned());
    });
    rx
}

/// The text once the reader finishes, or None when it hasn't by the deadline (or disconnected).
fn receive_until<T>(rx: &Receiver<T>, deadline: Option<Instant>) -> Result<T, ()> {
    match deadline {
        Some(deadline) => rx.recv_timeout(deadline.saturating_duration_since(Instant::now())).map_err(|_| ()),
        None => rx.recv().map_err(|_| ()),
    }
}

fn collect(rx: &Receiver<String>, deadline: Option<Instant>) -> Option<String> {
    receive_until(rx, deadline).ok()
}

/// ETXTBSY ("text file busy") is a race with another thread's fork that still holds a freshly
/// written executable open for writing; it clears within moments, so only that error is retried.
fn spawn_retrying_busy(command: &mut Command, retries: u32) -> Result<Child, RunError> {
    let mut attempts = 0;
    loop {
        match command.spawn() {
            Ok(child) => return Ok(child),
            Err(e) if e.raw_os_error() == Some(ETXTBSY) && attempts < retries => {
                attempts += 1;
                thread::sleep(BUSY_RETRY_WAIT);
            }
            Err(e) => return Err(RunError::Start(e.to_string())),
        }
    }
}
