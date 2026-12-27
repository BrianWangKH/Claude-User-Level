//! Lint gates: each runs one linter (ruff and pyright over Python paths, biome and tsc over TS/JS paths, clippy over a
//! Cargo manifest, golangci-lint over a Go module) and returns one `Report`.
//! A run that failed fails closed (`Status::Error`, or a block when the tool reported findings): a pass needs an exit
//! code the config lists as passing and a parsed report with no findings. A tool that is not installed (its path is
//! empty or names no file) or a type checker whose environment is missing is skipped instead, with a warning that says
//! what was not checked (`skip`). Tool paths, rule files, flags and exit codes all come from config.

pub mod baseline;
pub mod biome;
pub mod clippy;
pub mod config;
pub mod golangci;
pub mod load;
pub mod own;
pub mod pyright;
pub mod ruff;
pub mod sandbox;
pub mod skip;
pub mod tsc;

/// The shared runner, report and validation (crate gate-runner-core), re-exported.
pub use gate_runner_core::{report, runner, validate};

use config::Config;
use gate_runner_core::report::{decide, Finding, Report, Status};
use sandbox::Isolation;
use runner::{Invocation, Output, RunError, Runner};
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

/// The placeholder a rule template holds where the cognitive-complexity limit goes. It is quoted in the template, so
/// each template stays valid in its own format (TOML, JSON, YAML); `render_rule` replaces the quoted form.
pub const LIMIT_PLACEHOLDER: &str = "__COGNITIVE_COMPLEXITY_MAX__";
/// The placeholder for the function-length limit (`quality.function_lines_max`): clippy's too-many-lines threshold.
pub const LINES_PLACEHOLDER: &str = "__FUNCTION_LINES_MAX__";
/// The placeholder for the parameter-count limit (`quality.params_max`): ruff's max-args, clippy's too-many-arguments
/// threshold.
pub const PARAMS_PLACEHOLDER: &str = "__PARAMS_MAX__";
/// The placeholder for the block-nesting limit (`quality.nesting_max`): clippy's excessive-nesting-threshold, whose value
/// is the limit plus one, because clippy counts the function body as the first level (see `placeholder_values`).
pub const NESTING_PLACEHOLDER: &str = "__NESTING_MAX__";
/// The placeholder for the line-length limit (`quality.line_length_max`): ruff's E501 `max-line-length`.
pub const LINE_LENGTH_PLACEHOLDER: &str = "__LINE_LENGTH_MAX__";
/// Every placeholder a rule template may hold.
pub const PLACEHOLDERS: [&str; 5] =
    [LIMIT_PLACEHOLDER, LINES_PLACEHOLDER, PARAMS_PLACEHOLDER, NESTING_PLACEHOLDER, LINE_LENGTH_PLACEHOLDER];
/// The placeholders the clippy rule template holds: every one but the line length, which clippy has no rule for here.
pub const CLIPPY_PLACEHOLDERS: [&str; 4] = [LIMIT_PLACEHOLDER, LINES_PLACEHOLDER, PARAMS_PLACEHOLDER, NESTING_PLACEHOLDER];

/// What a gate needs from its caller: the config, the tool runner, and what the skip probes see (`skip`).
pub struct Context<'a> {
    pub config: &'a Config,
    pub runner: &'a dyn Runner,
    /// The checked repository's root: where the `.venv` probe looks and where the `node_modules` search stops.
    pub repo: &'a Path,
    /// Whether the gate's own environment sets the Python environment variable (`lint_gate.python_env_variable`).
    pub python_env_active: bool,
}

/// What a gate run gave: its report (pass, block or error), or a skip because nothing was checked (`skip::Skip`).
#[derive(Debug)]
pub enum Outcome {
    Ran(Report),
    Skipped(skip::Skip),
}

impl From<Report> for Outcome {
    fn from(report: Report) -> Outcome {
        Outcome::Ran(report)
    }
}

impl Outcome {
    /// The report of a run that happened.
    ///
    /// # Panics
    ///
    /// The run was skipped: a caller that expects a run (a test) gets the skip's warning in the message.
    #[must_use]
    #[track_caller]
    pub fn ran(self) -> Report {
        match self {
            Outcome::Ran(report) => report,
            Outcome::Skipped(skipped) => panic!("{} was skipped: {}", skipped.gate, skipped.warning),
        }
    }

    /// The process exit code: the report's (0, 1, 2) or the skip's (`lint_gate.skipped_exit_codes`).
    #[must_use]
    pub fn exit_code(&self) -> i32 {
        match self {
            Outcome::Ran(report) => report.exit_code(),
            Outcome::Skipped(skipped) => skipped.exit_code,
        }
    }

    /// The JSON the gate prints. A run has no `warnings` key; a skip has status `skipped` and its warning.
    #[must_use]
    pub fn to_json(&self) -> serde_json::Value {
        match self {
            Outcome::Ran(report) => report.to_json(),
            Outcome::Skipped(skipped) => skipped.to_json(),
        }
    }
}

/// One run of a configured tool. `new` leaves out everything a linter does not always need.
pub struct ToolRun<'a> {
    /// The tool's key in `lint_gate.tools`.
    pub tool: &'a str,
    pub args: Vec<String>,
    /// Set on top of the allowlisted caller variables; nothing else of the caller's environment reaches the tool.
    pub env: Vec<(String, String)>,
    /// Where the tool runs; None is the gate's own working directory.
    pub working_dir: Option<PathBuf>,
    /// The targets or the manifest: the tool may read their checkout.
    pub checked: &'a [PathBuf],
    /// The run's scratch directory, which the tool may write.
    pub scratch: Option<&'a Path>,
    /// Rule files the tool reads where they are installed (a rendered one is in the scratch directory).
    pub rule_files: Vec<PathBuf>,
}

impl<'a> ToolRun<'a> {
    #[must_use]
    pub fn new(tool: &'a str, args: Vec<String>, checked: &'a [PathBuf]) -> ToolRun<'a> {
        ToolRun { tool, args, env: vec![], working_dir: None, checked, scratch: None, rule_files: vec![] }
    }
}

/// Runs a tool with the configured environment allowlist and spawn-retry count, in the sandbox unless the config was made
/// for a library caller (`sandbox::Isolation`). The one place a linter is started.
///
/// # Errors
///
/// The tool path is not usable (see `Config::tool`), or the run fails: the sandbox can't be made, the tool could not
/// start, was killed, or got no complete input.
pub fn invoke(ctx: &Context, run: &ToolRun) -> Result<Output, String> {
    let invocation = Invocation {
        program: ctx.config.tool(run.tool)?,
        args: run.args.clone(),
        env: run.env.clone(),
        timeout: None,
        inherit_env: ctx.config.env_allowlist().to_vec(),
        spawn_retries: ctx.config.spawn_busy_retries_count(),
        working_dir: run.working_dir.clone(),
        stdout_file: None,
    };
    let result = match &ctx.config.isolation {
        Isolation::Sandboxed(sandbox) => sandbox.run(ctx, run, invocation),
        Isolation::Unsandboxed => ctx.runner.run_with_input(&invocation, None),
    };
    let tool = run.tool;
    result.map_err(|e| match e {
        RunError::Start(message) => format!("{tool} could not start: {message}"),
        RunError::Timeout => format!("{tool} timed out"),
        RunError::Killed => format!("{tool} was killed by a signal"),
        RunError::Input(message) => format!("{tool} got no complete input: {message}"),
    })
}

/// A private directory for one tool run, made 0700 under the system temp directory and removed on drop. A clippy
/// run's cargo target directory and its rendered rule file live here, so the checked repository is never written.
pub struct Scratch(PathBuf);

impl Scratch {
    /// # Errors
    ///
    /// The directory cannot be created.
    pub fn new(tag: &str) -> Result<Scratch, String> {
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_nanos());
        // nosemgrep: temp-dir — create a unique directory atomically with owner-only permissions.
        let dir = std::env::temp_dir().join(format!("lint-gate-{tag}-{}-{nanos}", std::process::id()));
        std::fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|e| format!("scratch directory {} can't be created ({e})", dir.display()))?;
        Ok(Scratch(dir))
    }

    #[must_use]
    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// The values of the placeholders, all read from config: the cognitive-complexity limit (`lint_gate`), the function-length,
/// parameter-count, nesting and line-length limits (the home's `quality` section). Each rule file renders the ones it holds.
#[must_use]
pub fn placeholder_values(config: &Config) -> [(&'static str, u64); 5] {
    [
        (LIMIT_PLACEHOLDER, config.cognitive_complexity_max()),
        (LINES_PLACEHOLDER, config.quality().function_lines),
        (PARAMS_PLACEHOLDER, config.quality().params),
        // clippy's excessive-nesting-threshold counts the function body as one level (probe: threshold 4 passes three
        // nested ifs and flags four), so the threshold that allows `nesting_max` nested blocks is one more.
        (NESTING_PLACEHOLDER, config.quality().nesting + 1),
        (LINE_LENGTH_PLACEHOLDER, config.quality().line_length),
    ]
}

/// Renders the rule template `template` into the file `out` (in a scratch directory). Each placeholder in `required` must
/// be held by the template exactly once, quoted, and is replaced by its value from `values`, so the template stays valid
/// in its own format. A placeholder the template holds that is not in `required` is an error: no template keeps an
/// unrendered limit. The gate's tools get this rendered copy, never the checked tree's config.
///
/// # Errors
///
/// The template cannot be read; a required placeholder is not quoted exactly once (or its bare token appears other
/// than in that quote); the template holds a placeholder the rule does not take; a required placeholder has no value;
/// or the rendered copy cannot be written.
pub fn render_rule(template: &Path, out: &Path, required: &[&str], values: &[(&str, u64)]) -> Result<(), String> {
    let shown = template.display();
    let mut text = std::fs::read_to_string(template).map_err(|e| format!("rule template {shown} can't be read ({e})"))?;
    if let Some(extra) = PLACEHOLDERS.into_iter().find(|name| text.contains(*name) && !required.contains(name)) {
        return Err(format!("rule template {shown} holds {extra}, which this rule does not take"));
    }
    for &name in required {
        let quoted = format!("\"{name}\"");
        if text.matches(&quoted).count() != 1 || text.matches(name).count() != 1 {
            return Err(format!("rule template {shown} must hold {quoted} exactly once"));
        }
        let value = values
            .iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| *value)
            .ok_or_else(|| format!("rule template {shown} needs {name} but no value is given for it"))?;
        text = text.replace(&quoted, &value.to_string());
    }
    std::fs::write(out, text).map_err(|e| format!("rendered rule {} can't be written ({e})", out.display()))
}

/// Every path argument must be usable as a plain path (not an option), as security-gate checks them.
///
/// # Errors
///
/// No path is given, or one of them is an option or otherwise not a plain argument.
pub fn plain_paths(what: &str, paths: &[PathBuf]) -> Result<(), String> {
    if paths.is_empty() {
        return Err(format!("no {what} given"));
    }
    for path in paths {
        validate::plain_arg(what, &path.display().to_string())?;
    }
    Ok(())
}

/// The longest part of a tool's stderr an error report carries, in characters.
const STDERR_MAX_CHARS: usize = 1000;

/// The outcome of a tool run that happened. A block exit with no finding is an error (the report cannot explain the block).
/// An error with no finding gets the end of the tool's stderr as its last problem: that is where a tool names a missing
/// dependency or toolchain.
#[must_use]
pub fn judge(ctx: &Context, gate: &str, output: &Output, findings: Vec<Finding>, mut problems: Vec<String>) -> Outcome {
    let (codes, exit) = (ctx.config.exit_codes(gate), output.exit_code);
    if problems.is_empty() && codes.block.contains(&exit) && findings.is_empty() {
        problems.push(format!("{gate} exited {exit} (block) but its report has no finding"));
    }
    let mut report = decide(gate, exit, &codes, findings, problems);
    let stderr = output.stderr.trim();
    if report.status == Status::Error && report.findings.is_empty() && !stderr.is_empty() {
        let skipped = stderr.chars().count().saturating_sub(STDERR_MAX_CHARS);
        report.problems.push(format!("{gate} stderr: {}", stderr.chars().skip(skipped).collect::<String>()));
    }
    report.into()
}
