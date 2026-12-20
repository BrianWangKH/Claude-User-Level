//! `security-gate`: runs one security tool per subcommand and prints one JSON report on stdout.
//! Exit code: 0 pass, 1 block, 2 error, and the skip code (`security_gate.skipped_exit_codes`, 3) when a scan's engine,
//! rules or database is not installed: that scan did not run, its report says what it did not scan. Config: `--config <file>` (a JSON file with a
//! `security_gate` section), else the home's `config/home.json` merged with `config/local.json`.

use security_gate_core::clock::SystemClock;
use security_gate_core::config::Config;
use security_gate_core::gates::input::Input;
use security_gate_core::gates::{cargo_audit, gitleaks, guarddog, osv, semgrep};
use gate_runner_core::config_merge;
use security_gate_core::home::home_root;
use security_gate_core::report::{Report, Status};
use security_gate_core::Outcome;
use security_gate_core::runner::ProcessRunner;
use security_gate_core::Context;
use serde_json::{json, Value};
use std::env;
use std::fs::{self, File};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{self, ExitCode};
use std::time::{SystemTime, UNIX_EPOCH};

const NAME: &str = "security-gate";
const SECTION: &str = "security_gate";
/// The sandbox layer's section (gate-runner-core's Settings), read beside SECTION by every scanner run.
const SANDBOX_SECTION: &str = "gate_sandbox";
const DRIVER_SECTION: &str = "driver";
const WHEELS_KEY: &str = "driver_wheels";
/// The name prefix of every scratch directory this gate makes (stale ones are matched by it).
const SCRATCH_PREFIX: &str = "security-gate-scratch-";
/// The lock file inside a scratch directory, held exclusively by the run that owns it.
const LOCK_FILE: &str = ".lock";
/// Options that take exactly one value: a repeat is a usage error, never a silent choice of one value. `--path`
/// takes several values (gitleaks), so it is not in the list.
const SINGLE_VALUED: [&str; 5] = ["--repo", "--range", "--name", "--version", "--ecosystem"];
const USAGE: &str = "usage: security-gate [--config <file>] gitleaks (--repo <dir> --range <rev> | --path <path>...) | semgrep (--path <path>... | --repo <dir> --range <rev>) | osv (--path <path>... | --repo <dir> --range <rev>) | cargo-audit (same as osv) | guarddog (--path <path>... | --repo <dir> --range <rev>) | guarddog --ecosystem <pypi|npm> --name <pkg> [--version <v>] | check | resolve --out <file>";

/// The input form of a call: paths, or a commit range in a repository.
enum Source {
    Paths(Vec<PathBuf>),
    Range { repo: PathBuf, range: String },
}

impl Source {
    fn input(&self) -> Input<'_> {
        match self {
            Source::Paths(paths) => Input::Paths(paths),
            Source::Range { repo, range } => Input::Range { repo: repo.as_path(), range },
        }
    }
}

enum Call {
    GitleaksRange { repo: PathBuf, range: String },
    GitleaksPaths { paths: Vec<PathBuf> },
    Semgrep { source: Source },
    /// The lockfile scanners read the files of their input whose names the config lists (`scan_lockfiles`).
    Osv { source: Source },
    CargoAudit { source: Source },
    Guarddog { ecosystem: String, name: String, version: Option<String> },
    GuarddogInputs { source: Source },
}

fn main() -> ExitCode {
    // nosemgrep: args — the CLI intentionally parses argv; it is not used to make a security decision.
    let args: Vec<String> = env::args().skip(1).collect();
    let report = execute(&args);
    println!("{}", report.to_json());
    ExitCode::from(report.exit_code() as u8)
}

fn execute(args: &[String]) -> Outcome {
    let (config_file, rest) = match split_config(args) {
        Ok(split) => split,
        Err(problem) => return Report::error(NAME, problem).into(),
    };
    let Some((sub, options)) = rest.split_first() else {
        return Report::error(NAME, USAGE.into()).into();
    };
    if sub == "resolve" || sub == "check" {
        return settings(sub, options, config_file.as_deref()).into();
    }
    let call = match parse_call(sub, options) {
        Ok(call) => call,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let home = match home_root(NAME, env!("CARGO_MANIFEST_DIR")) {
        Ok(home) => home,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let sections = match load_sections(config_file.as_deref(), &home) {
        Ok(sections) => sections,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let config = match sections.config(&home) {
        Ok(config) => config,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let scratch = match make_scratch() {
        Ok(scratch) => scratch,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let clock = SystemClock;
    let runner = ProcessRunner;
    let ctx = Context {
        config: &config,
        runner: &runner,
        clock: &clock,
        scratch: scratch.dir.as_path(),
    };
    let report = match call {
        Call::GitleaksRange { repo, range } => gitleaks::run(&ctx, &repo, &range),
        Call::GitleaksPaths { paths } => gitleaks::run_paths(&ctx, &paths),
        Call::Semgrep { source } => semgrep::run(&ctx, &source.input()),
        Call::Osv { source } => osv::run(&ctx, &source.input(), Some(ctx.config.osv_lockfile_names())),
        Call::CargoAudit { source } => {
            cargo_audit::run(&ctx, &source.input(), Some(ctx.config.cargo_audit_lockfile_names()))
        }
        Call::Guarddog { ecosystem, name, version } => {
            guarddog::run(&ctx, &ecosystem, &name, version.as_deref())
        }
        Call::GuarddogInputs { source } => {
            let names: Vec<String> = ctx.config.guarddog_lockfile_names().values().flatten().cloned().collect();
            guarddog::run_lockfiles(&ctx, &source.input(), Some(&names))
        }
    };
    report
}

/// `resolve --out <file>` writes the live settings (security_gate, gate_sandbox and driver.driver_wheels: the home config with the local file
/// over it) to `<file>` (mode 0600). `check` loads them (`--config <file>`, else the live ones) and verifies every
/// setting the calls read. Both print one report; their problems are configuration text (paths and names), not findings.
fn settings(sub: &str, options: &[String], config_file: Option<&str>) -> Report {
    let home = match home_root(NAME, env!("CARGO_MANIFEST_DIR")) {
        Ok(home) => home,
        Err(problem) => return Report::error(sub, problem),
    };
    if sub == "resolve" {
        return match (config_file, options) {
            (None, [flag, out]) if flag.as_str() == "--out" => match resolve_into(&home, Path::new(out)) {
                Ok(()) => pass(sub),
                Err(problem) => Report::error(sub, problem),
            },
            _ => Report::error(sub, format!("resolve takes no --config and --out <file> only\n{USAGE}")),
        };
    }
    if !options.is_empty() {
        return Report::error(sub, format!("check takes no options\n{USAGE}"));
    }
    let sections = match load_sections(config_file, &home) {
        Ok(sections) => sections,
        Err(problem) => return Report::error(sub, problem),
    };
    let config = match sections.config(&home) {
        Ok(config) => config,
        Err(problem) => return Report::error(sub, problem),
    };
    let problems = config.settings_problems();
    if problems.is_empty() {
        pass(sub)
    } else {
        Report {
            gate: sub.to_string(),
            status: Status::Error,
            findings: vec![],
            problems,
            notes: vec![],
        }
    }
}

fn pass(gate: &str) -> Report {
    Report {
        gate: gate.to_string(),
        status: Status::Pass,
        findings: vec![],
        problems: vec![],
        notes: vec![],
    }
}

fn resolve_into(home: &Path, out: &Path) -> Result<(), String> {
    let sections = default_sections(home)?;
    let text = json!({
        SECTION: sections.security_gate,
        SANDBOX_SECTION: sections.gate_sandbox,
        DRIVER_SECTION: { WHEELS_KEY: sections.wheels },
    })
    .to_string();
    let _ = fs::remove_file(out);
    let mut file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(out)
        .map_err(|e| format!("{} can't be created ({e})", out.display()))?;
    file.write_all(text.as_bytes())
        .map_err(|e| format!("{} can't be written ({e})", out.display()))
}

/// Pulls `--config <file>` out of the arguments; the rest is the subcommand and its options.
fn split_config(args: &[String]) -> Result<(Option<String>, Vec<String>), String> {
    let mut config = None;
    let mut rest = Vec::new();
    let mut i = 0;
    while i < args.len() {
        if args[i] == "--config" {
            if config.is_some() {
                return Err(format!("--config is given more than once; it takes one file\n{USAGE}"));
            }
            let file = args.get(i + 1).ok_or("--config needs a file")?;
            config = Some(file.clone());
            i += 2;
        } else {
            rest.push(args[i].clone());
            i += 1;
        }
    }
    Ok((config, rest))
}

fn parse_call(sub: &str, options: &[String]) -> Result<Call, String> {
    let allowed: &[&str] = match sub {
        "gitleaks" => &["--repo", "--range", "--path"],
        "semgrep" => &["--path", "--repo", "--range"],
        "osv" | "cargo-audit" => &["--path", "--repo", "--range"],
        "guarddog" => &["--ecosystem", "--name", "--version", "--path", "--repo", "--range"],
        other => return Err(format!("unknown gate {other:?}\n{USAGE}")),
    };
    let mut values: Vec<(String, String)> = Vec::new();
    let mut i = 0;
    while i < options.len() {
        let key = options[i].as_str();
        if !allowed.contains(&key) {
            return Err(format!("{sub} does not take {key}\n{USAGE}"));
        }
        if SINGLE_VALUED.contains(&key) && values.iter().any(|(k, _)| k == key) {
            return Err(format!("{key} is given more than once; it takes one value\n{USAGE}"));
        }
        let value = options
            .get(i + 1)
            .ok_or_else(|| format!("{key} needs a value"))?;
        values.push((key.to_string(), value.clone()));
        i += 2;
    }
    let all = |key: &str| -> Vec<PathBuf> {
        values
            .iter()
            .filter(|(k, _)| k == key)
            .map(|(_, v)| PathBuf::from(v))
            .collect()
    };
    let one = |key: &str| -> Option<String> {
        values.iter().rev().find(|(k, _)| k == key).map(|(_, v)| v.clone())
    };
    let required = |key: &str| one(key).ok_or_else(|| format!("{sub} needs {key}\n{USAGE}"));
    // The input form: exactly one of --path (one or more), or --repo and --range.
    let source = || -> Result<Source, String> {
        let paths = all("--path");
        let range_form = one("--repo").is_some() || one("--range").is_some();
        if !paths.is_empty() && range_form {
            return Err(format!("{sub} takes one input form: --path, or --repo and --range, not both\n{USAGE}"));
        }
        if !paths.is_empty() {
            return Ok(Source::Paths(paths));
        }
        if !range_form {
            return Err(format!("{sub} needs --path, or --repo and --range\n{USAGE}"));
        }
        Ok(Source::Range { repo: PathBuf::from(required("--repo")?), range: required("--range")? })
    };
    match sub {
        "gitleaks" => {
            // Exactly one input form: --repo and --range (a range), or --path (one or more paths). Never both.
            let paths = all("--path");
            let range_form = one("--repo").is_some() || one("--range").is_some();
            match (paths.is_empty(), range_form) {
                (false, true) => Err(format!("gitleaks takes either --repo and --range or --path, not both\n{USAGE}")),
                (true, false) => Err(format!("gitleaks needs --repo and --range, or --path\n{USAGE}")),
                (false, false) => Ok(Call::GitleaksPaths { paths }),
                (true, true) => Ok(Call::GitleaksRange {
                    repo: PathBuf::from(required("--repo")?),
                    range: required("--range")?,
                }),
            }
        }
        "semgrep" => Ok(Call::Semgrep { source: source()? }),
        "osv" => Ok(Call::Osv { source: source()? }),
        "cargo-audit" => Ok(Call::CargoAudit { source: source()? }),
        _ => {
            let by_name = one("--ecosystem").is_some() || one("--name").is_some() || one("--version").is_some();
            let input_given = !all("--path").is_empty() || one("--repo").is_some() || one("--range").is_some();
            if input_given {
                if by_name {
                    return Err(format!("guarddog input forms take no --ecosystem, --name or --version\n{USAGE}"));
                }
                return Ok(Call::GuarddogInputs { source: source()? });
            }
            let ecosystem = required("--ecosystem")?;
            Ok(Call::Guarddog {
                ecosystem,
                name: required("--name")?,
                version: one("--version"),
            })
        }
    }
}

/// The settings the gate reads: two whole sections, and from `driver` only the directory of the installed wheels.
struct Sections {
    security_gate: Value,
    gate_sandbox: Value,
    wheels: Option<String>,
}

impl Sections {
    fn config(&self, home: &Path) -> Result<Config, String> {
        Ok(Config::from_sections(&self.security_gate, &self.gate_sandbox, home)?.with_wheels(self.wheels.clone()))
    }
}

fn wheels_of(driver: Option<&Value>) -> Option<String> {
    driver?.get(WHEELS_KEY)?.as_str().map(str::to_string)
}

/// The sections: from `--config`, else home.json with local.json merged in.
fn load_sections(config_file: Option<&str>, home: &Path) -> Result<Sections, String> {
    match config_file {
        Some(file) => {
            let all = read_json(Path::new(file))?;
            let section_of = |name: &str| {
                all.get(name)
                    .cloned()
                    .ok_or_else(|| format!("{file} has no {name} section"))
            };
            Ok(Sections {
                security_gate: section_of(SECTION)?,
                gate_sandbox: section_of(SANDBOX_SECTION)?,
                wheels: wheels_of(all.get(DRIVER_SECTION)),
            })
        }
        None => default_sections(home),
    }
}

fn default_sections(home: &Path) -> Result<Sections, String> {
    let all = config_merge::load(home)?;
    Ok(Sections {
        security_gate: config_merge::section(home, SECTION)?,
        gate_sandbox: config_merge::section(home, SANDBOX_SECTION)?,
        wheels: wheels_of(all.get(DRIVER_SECTION)),
    })
}

fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| format!("{}: can't read ({e})", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))
}

/// The private scratch directory of one run: the materialised content and the tool's report file. Removed when
/// dropped, so every return path (and a panic) removes it. The run holds an exclusive lock on `LOCK_FILE` inside it
/// for its whole life: the kernel drops the lock when the process dies, so a directory whose lock can be taken is a
/// killed run's leftover.
struct Scratch {
    dir: PathBuf,
    _lock: File,
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

/// A new scratch directory `<SCRATCH_PREFIX><pid>-<nanos>` (0700) in the temporary directory, locked by this run.
/// Scratch directories that no live run holds are removed first (see `remove_stale`).
fn make_scratch() -> Result<Scratch, String> {
    // nosemgrep: temp-dir — the final directory is created exclusively with mode 0700 and then locked.
    let root = env::temp_dir();
    let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
    let dir = root.join(format!("{SCRATCH_PREFIX}{}-{nanos}", process::id()));
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&dir)
        .map_err(|e| format!("scratch directory {} can't be created ({e})", dir.display()))?;
    let lock = match lock_scratch(&dir) {
        Ok(lock) => lock,
        Err(problem) => {
            let _ = fs::remove_dir_all(&dir);
            return Err(problem);
        }
    };
    let scratch = Scratch { dir, _lock: lock };
    let own_uid = fs::symlink_metadata(&scratch.dir)
        .map(|meta| meta.uid())
        .map_err(|e| format!("scratch directory {} can't be read ({e})", scratch.dir.display()))?;
    remove_stale(&root, own_uid);
    Ok(scratch)
}

/// Creates the lock file of a scratch directory and takes its exclusive lock. A lock that can't be taken is an error.
fn lock_scratch(dir: &Path) -> Result<File, String> {
    let path = dir.join(LOCK_FILE);
    let file = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .open(&path)
        .map_err(|e| format!("scratch lock {} can't be created ({e})", path.display()))?;
    file.try_lock()
        .map_err(|e| format!("scratch lock {} can't be taken ({e})", path.display()))?;
    Ok(file)
}

/// Removes the scratch directories no live run holds: named by this gate's prefix, a real directory (not a link)
/// owned by this user, whose lock file can be locked by this process. A live run keeps its lock, so its directory is
/// never touched. A directory without a lock file is kept (not this gate's, or not yet locked by its run).
///
/// The window between a run's `create_dir` and its lock is a race with a concurrent start: the lock is taken at once,
/// and a directory removed in that window makes the run fail closed (an error, its writes fail), never pass.
fn remove_stale(root: &Path, own_uid: u32) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        let is_scratch = entry
            .file_name()
            .to_str()
            .is_some_and(|name| name.starts_with(SCRATCH_PREFIX));
        if !is_scratch {
            continue;
        }
        let path = entry.path();
        let Ok(meta) = fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.is_dir() || meta.uid() != own_uid || !is_unlocked(&path.join(LOCK_FILE)) {
            continue;
        }
        let _ = fs::remove_dir_all(&path);
    }
}

/// True when `lock` is a regular file this process can lock exclusively, so no live run holds it. A missing or
/// unreadable file, or a lock held by a live run, is not stale.
fn is_unlocked(lock: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(lock) else {
        return false;
    };
    if !meta.is_file() {
        return false;
    }
    match File::open(lock) {
        Ok(file) => file.try_lock().is_ok(),
        Err(_) => false,
    }
}
