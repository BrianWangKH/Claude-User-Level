//! The command of one run in a slot's copy: the placeholders of a template filled, the environment and the sandbox policy
//! the run gets (the same for a mutant run, the contexts baseline and its helper). Templates are filled here; the argv
//! that is built from them (node ids, the fallback tests) is appended literally, so a node id with braces is never
//! read as a placeholder.

use crate::command::TestCommand;
use coverage_gate_core::placeholders;
use coverage_gate_core::{paths, HomeConfig};
use gate_runner_core::runner::Invocation;
use gate_runner_core::sandbox::Policy;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// A template argv with its runtime fields filled: {repo} and {root} are the copy, {workers} the given count.
pub fn fill(template: &[String], copy: &Path, workers: u64) -> Result<Vec<String>, String> {
    placeholders::expand_argv(template, &fields(copy, workers), &[])
}

fn fields(copy: &Path, workers: u64) -> BTreeMap<String, String> {
    let copy_text = copy.display().to_string();
    BTreeMap::from([
        ("repo".to_string(), copy_text.clone()),
        ("root".to_string(), copy_text),
        ("workers".to_string(), workers.to_string()),
    ])
}

/// What every run in one slot shares: the home, the language's command, the slot's scratch directory and its copy.
pub struct Slot<'a> {
    pub home: &'a HomeConfig,
    pub command: &'a TestCommand,
    /// The slot's scratch directory: its home, its tmp, and the writable place of a run's own files.
    pub dir: &'a Path,
    pub copy: &'a Path,
    pub timeout: Option<Duration>,
}

impl Slot<'_> {
    /// The invocation of the concrete `argv` (program first) in the copy's command directory, with the profile's env,
    /// the home's env, `extra_env` (a run's own variables, after the profile's) and the TMPDIR and HOME of the slot.
    pub fn invocation(&self, argv: &[String], extra_env: Vec<(String, String)>, workers: u64) -> Result<(Invocation, Policy), String> {
        let Some((program, args)) = argv.split_first() else {
            return Err("the test command is empty".to_string());
        };
        let copy_text = self.copy.display().to_string();
        let values = fields(self.copy, workers);
        let mut own = Vec::new();
        for (name, value) in &self.command.env {
            own.push((name.clone(), placeholders::fill(value, &values)?));
        }
        set_default(&mut own, "PYTHONDONTWRITEBYTECODE", "1");
        let mut env = self.home.env_set.clone();
        env.push(("HOME".to_string(), self.dir.join("home").display().to_string()));
        env.extend(own);
        env.extend(extra_env);
        env.push(("TMPDIR".to_string(), self.dir.display().to_string()));
        let invocation = Invocation {
            program: PathBuf::from(program),
            args: args.to_vec(),
            env,
            timeout: self.timeout,
            inherit_env: self.home.env_pass.clone(),
            spawn_retries: self.home.spawn_retries,
            working_dir: Some(PathBuf::from(paths::join_absolute(&copy_text, &self.command.cwd))),
            stdout_file: None,
        };
        let policy = Policy {
            writable: vec![self.copy.to_path_buf(), self.dir.to_path_buf()],
            readable: Vec::new(),
            protect: Vec::new(),
            tmp_dir: Some(self.dir.join("tmp")),
            list_root_only: false,
        };
        Ok((invocation, policy))
    }

    /// The absolute working directory of the test command in the copy (pytest's --rootdir).
    pub fn command_dir(&self) -> String {
        paths::join_absolute(&self.copy.display().to_string(), &self.command.cwd)
    }
}

fn set_default(env: &mut Vec<(String, String)>, name: &str, value: &str) {
    if !env.iter().any(|(key, _)| key == name) {
        env.push((name.to_string(), value.to_string()));
    }
}
