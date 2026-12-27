//! The sandbox of the native linters. A linter can run code of the checked project (clippy runs its build scripts and proc
//! macros), so each one runs in the shared gate sandbox (gate-runner-core's sandbox.rs: bwrap with no network, its own
//! processes, an empty `/run`, a cleared environment and the seccomp filter), and inside it under the Landlock rules of
//! `driver/landlock_rules.py`, with or without a pinned launcher. This file says what a linter is granted:
//! - read: the checkout, the git directories the caller names, its executable, `lint_gate.sandbox_read` of its tool, its rule
//!   file, and the system paths of `driver.driver_landlock_read_paths` (those outside the home);
//! - write: the run's scratch directory and a private /tmp, both removed after the run.
//!
//! Every path comes from the home's config or the caller's arguments, never from the environment, which a checked repo's
//! settings can set. A sandbox that can't be made is an error; the tool then never runs.

use crate::config::Config;
use crate::skip::repo_root;
use crate::{Context, Scratch, ToolRun};
use gate_runner_core::config_values;
use gate_runner_core::runner::{Invocation, Output, RunError};
use gate_runner_core::sandbox::{
    account_home, expand, run_sandboxed, settings_from_section, tool_paths, Policy, Settings, SYSTEM_READ,
};
use serde_json::Value;
use std::path::{Path, PathBuf};

/// The program that sets the Landlock rules and becomes the tool, under the Claude home root.
const RULES_PROGRAM: &str = "driver/landlock_rules.py";

/// How the tools run: in the sandbox (the CLI, always), or plain with a runner of the caller's (library tests).
#[derive(Clone, Debug)]
pub enum Isolation {
    Sandboxed(Box<Sandbox>),
    Unsandboxed,
}

/// The sandbox of one lint-gate run: the shared settings, the Landlock program and the caller's git directories.
#[derive(Clone, Debug)]
pub struct Sandbox {
    settings: Settings,
    python: PathBuf,
    rules_program: PathBuf,
    system_read: Vec<PathBuf>,
    write_files: Vec<PathBuf>,
    git_dirs: Vec<PathBuf>,
}

impl Sandbox {
    /// `gate_sandbox` and `driver` are the sections of the home's config, `home` is the Claude home root. The shared
    /// `home_read` and `home_write` grants serve the test commands: a linter gets neither.
    ///
    /// # Errors
    ///
    /// A value of a section is missing or malformed, or a git directory is not an absolute path to a directory.
    pub fn from_sections(gate_sandbox: &Value, driver: &Value, home: &Path, git_dirs: Vec<PathBuf>) -> Result<Sandbox, String> {
        let settings = settings_from_section(gate_sandbox)?;
        let driver = driver.as_object().ok_or("driver must be a JSON object")?;
        let outside_home = |path: &str| -> Result<Vec<PathBuf>, String> {
            let listed = config_values::strings(driver, path)?;
            Ok(listed.iter().filter(|entry| !entry.starts_with('~')).map(PathBuf::from).collect())
        };
        if let Some(bad) = git_dirs.iter().find(|dir| !dir.is_absolute() || !dir.is_dir()) {
            return Err(format!("git directory {} is not an absolute path to a directory", bad.display()));
        }
        Ok(Sandbox {
            settings: Settings { home_read: vec![], home_write: vec![], ..settings },
            python: PathBuf::from(config_values::text(driver, "driver.driver_red_check_landlock_python")?),
            rules_program: home.join(RULES_PROGRAM),
            system_read: outside_home("driver.driver_landlock_read_paths")?,
            write_files: outside_home("driver.driver_landlock_write_file_paths")?,
            git_dirs,
        })
    }

    /// The config with every tool run in this sandbox.
    #[must_use]
    pub fn around(self, mut config: Config) -> Config {
        config.isolation = Isolation::Sandboxed(Box::new(self));
        config
    }

    /// Runs `invocation`, the tool of `run`, in the sandbox.
    ///
    /// # Errors
    ///
    /// The policy can't be made, or the errors of `run_sandboxed`.
    pub fn run(&self, ctx: &Context, run: &ToolRun, mut invocation: Invocation) -> Result<Output, RunError> {
        let tmp = Scratch::new("tmp").map_err(RunError::Start)?;
        let cwd = match invocation.working_dir.take() {
            Some(dir) => dir,
            None => std::env::current_dir()
                .map_err(|e| RunError::Start(format!("the working directory can't be read ({e})")))?,
        };
        let policy = self.policy(ctx, run, &invocation.program, tmp.path()).map_err(RunError::Start)?;
        let command = Invocation { working_dir: Some(cwd), ..self.under_rules(invocation, &policy) };
        run_sandboxed(ctx.runner, &command, None, &self.settings, &policy)
    }

    /// What the run may read and write.
    fn policy(&self, ctx: &Context, run: &ToolRun, tool: &Path, tmp: &Path) -> Result<Policy, String> {
        let home = account_home()?;
        let mut readable = checkouts(ctx, run.checked, &home)?;
        readable.extend(self.git_dirs.iter().cloned());
        readable.extend(tool_paths(tool)?);
        readable.extend(tool_paths(&self.python)?);
        readable.push(self.rules_program.clone());
        readable.extend(run.rule_files.iter().cloned());
        readable.extend(ctx.config.sandbox_read.get(run.tool).into_iter().flatten().map(|path| expand(&home, path)));
        Ok(Policy {
            writable: run.scratch.map(Path::to_path_buf).into_iter().collect(),
            readable: outermost(readable),
            tmp_dir: Some(tmp.to_path_buf()),
            ..Policy::default()
        })
    }

    /// The invocation with the Landlock program in front of it, which grants what the policy grants and the system paths.
    fn under_rules(&self, invocation: Invocation, policy: &Policy) -> Invocation {
        let mut args: Vec<String> = ["-I", "-S", "-B"].map(String::from).to_vec();
        args.push(text(&self.rules_program));
        let private_tmp = PathBuf::from("/tmp");
        for path in policy.writable.iter().chain([&private_tmp]).chain(&self.write_files) {
            args.extend(["--rw".to_string(), text(path)]);
        }
        for path in self.system_read.iter().chain(&policy.readable) {
            args.extend(["--ro".to_string(), text(path)]);
        }
        args.extend(["--".to_string(), text(&invocation.program)]);
        args.extend(invocation.args);
        Invocation { program: self.python.clone(), args, ..invocation }
    }
}

/// The checkouts the run reads: the repo the gate runs in, and for a target or manifest outside it that path's own repo
/// root. One that holds the home would show everything the sandbox hides: an error.
fn checkouts(ctx: &Context, checked: &[PathBuf], home: &Path) -> Result<Vec<PathBuf>, String> {
    let mut roots = vec![ctx.repo.to_path_buf()];
    for path in checked.iter().filter(|path| path.is_absolute() && !path.starts_with(ctx.repo)) {
        roots.extend(path.parent().map(|dir| repo_root(dir, ctx.config.repo_root_marker())));
    }
    match roots.iter().find(|root| home.starts_with(root)) {
        Some(root) => Err(format!("the checkout {} holds the home directory, which a linter must not read", root.display())),
        None => Ok(roots),
    }
}

/// The paths without those the sandbox already shows: the system paths, and a path below another one of the list.
fn outermost(mut paths: Vec<PathBuf>) -> Vec<PathBuf> {
    paths.retain(|path| !SYSTEM_READ.iter().any(|system| path.starts_with(system)));
    paths.sort();
    let mut kept: Vec<PathBuf> = Vec::new();
    for path in paths {
        if !kept.iter().any(|root| path.starts_with(root)) {
            kept.push(path);
        }
    }
    kept
}

fn text(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}
