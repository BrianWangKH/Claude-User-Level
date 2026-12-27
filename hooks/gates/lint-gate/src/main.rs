//! `lint-gate`: runs one linter per subcommand and prints one JSON report on stdout.
//! Exit code: 0 pass, 1 block, 2 error, 3 skipped (the tool is not installed or its environment is missing: nothing was
//! checked, and the report's warnings say what). Config: `--config <file>` (a JSON file with a `lint_gate` section
//! and optionally a `gate_sandbox` section), else the home it runs from: the home of an installed executable
//! (`<home>/hooks/bin/lint-gate`, which must hold `config/home.json`), or the source tree's `config/home.json` when run
//! from the source.
//! `ruff` reports only the findings the change brings, judged against the diff base `own` uses (`lint_gate_core::ruff`).
//! Every linter runs in the gate sandbox (`lint_gate_core::sandbox`); no option turns it off. `--git-dir <dir>` lets it read
//! a git directory of the checkout (a linked worktree's lies outside it); the gate never follows the checkout's own `.git`
//! file, which the checked code could have written.

use gate_runner_core::home::home_root;
use gate_runner_core::report::Report;
use gate_runner_core::runner::ProcessRunner;
use lint_gate_core::config::Config;
use lint_gate_core::sandbox::Sandbox;
use lint_gate_core::skip::repo_root;
use lint_gate_core::{biome, clippy, golangci, load, own, plain_paths, pyright, ruff, tsc, Context, Outcome};
use serde_json::Value;
use static_gate_core::cases;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const NAME: &str = "lint-gate";
const SECTION: &str = "lint_gate";
const SANDBOX_SECTION: &str = "gate_sandbox";
const OWN: &str = "own";
const CASES: &str = "cases";
const GIT_DIR_OPTION: &str = "--git-dir";
const USAGE: &str = "usage: lint-gate [--config <file>] (ruff|pyright|biome|tsc) --target <path>... [--git-dir <dir>]... | \
(clippy --manifest <Cargo.toml> | golangci-lint --manifest <go.mod>) [--git-dir <dir>]... | own --repo <dir> [--facts <file>] | \
cases --case-names <regex> [--group-names <regex>] --target <file>...";

enum Call {
    Ruff { targets: Vec<PathBuf> },
    Pyright { targets: Vec<PathBuf> },
    Biome { targets: Vec<PathBuf> },
    Tsc { targets: Vec<PathBuf> },
    Clippy { manifest: PathBuf },
    Golangci { manifest: PathBuf },
}

fn main() -> ExitCode {
    // nosemgrep: args — the CLI intentionally parses argv; it is not used to make a security decision.
    let args: Vec<String> = env::args().skip(1).collect();
    if args.first().is_some_and(|sub| sub == CASES) {
        return print_cases(&args[1..]);
    }
    let outcome = execute(&args);
    println!("{}", outcome.to_json());
    // The codes are 0 (pass), 1 (block), 2 (error) and the configured skip code; anything outside a byte is an error (2),
    // never a silent wrap.
    ExitCode::from(u8::try_from(outcome.exit_code()).unwrap_or(2))
}

/// `cases`: the test cases of the files (`static_gate_core::cases`) as JSON with exit 0, else an error report with exit 2. It
/// checks nothing and starts no tool, so it needs no config and no sandbox.
fn print_cases(options: &[String]) -> ExitCode {
    match parse_cases(options).and_then(|(files, names, groups)| cases::of_files(&files, &names, groups.as_deref())) {
        Ok(found) => {
            println!("{found}");
            ExitCode::SUCCESS
        }
        Err(problem) => {
            println!("{}", Report::error(CASES, problem).to_json());
            ExitCode::from(2)
        }
    }
}

fn parse_cases(options: &[String]) -> Result<(Vec<String>, String, Option<String>), String> {
    let (mut files, mut case_names, mut group_names) = (Vec::new(), None, None);
    for pair in options.chunks(2) {
        let [key, value] = pair else {
            return Err(format!("{} needs a value\n{USAGE}", pair[0]));
        };
        match key.as_str() {
            "--target" => files.push(value.clone()),
            "--case-names" => case_names = Some(value.clone()),
            "--group-names" => group_names = Some(value.clone()),
            other => return Err(format!("cases does not take {other}\n{USAGE}")),
        }
    }
    match case_names {
        Some(names) if !files.is_empty() => Ok((files, names, group_names)),
        _ => Err(format!("cases needs --case-names and at least one --target\n{USAGE}")),
    }
}

fn execute(args: &[String]) -> Outcome {
    let (config_file, rest) = match split_config(args) {
        Ok(split) => split,
        Err(problem) => return Report::error(NAME, problem).into(),
    };
    let Some((sub, options)) = rest.split_first() else {
        return Report::error(NAME, USAGE.into()).into();
    };
    if sub == OWN {
        return execute_own(config_file.as_deref(), options).into();
    }
    let (call, git_dirs) = match parse_call(sub, options) {
        Ok(parsed) => parsed,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let config = match load_config(config_file.as_deref(), git_dirs) {
        Ok(config) => config,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let cwd = match env::current_dir() {
        Ok(cwd) => cwd,
        Err(e) => return Report::error(sub, format!("the working directory can't be read ({e})")).into(),
    };
    // The probes of the skip rule start from the repo root (the checked tree) and the gate's own environment.
    let root = repo_root(&cwd, config.repo_root_marker());
    let python_env_active = env::var_os(config.python_env_variable()).is_some_and(|value| !value.is_empty());
    let runner = ProcessRunner;
    let ctx = Context { config: &config, runner: &runner, repo: &root, python_env_active };
    match call {
        // Only the findings the change brings, against the own check's diff base (lint_gate_core::ruff module doc).
        Call::Ruff { targets } => ruff::run_changed(&ctx, &targets),
        Call::Pyright { targets } => pyright::run(&ctx, &targets),
        Call::Biome { targets } => biome::run(&ctx, &targets),
        Call::Tsc { targets } => tsc::run(&ctx, &targets),
        Call::Clippy { manifest } => clippy::run(&ctx, &manifest),
        Call::Golangci { manifest } => golangci::run(&ctx, &manifest),
    }
}

/// `own --repo DIR [--facts FILE]`: the lint-gate own check's rules (`lint_gate_core::own`). It reads the home's quality limits
/// and language profiles, not the `lint_gate` section, so `--config` has no meaning here and is refused.
fn execute_own(config_file: Option<&str>, options: &[String]) -> Report {
    if config_file.is_some() {
        return Report::error(OWN, format!("own takes no --config\n{USAGE}"));
    }
    let (repo, facts) = match parse_own(options) {
        Ok(parsed) => parsed,
        Err(problem) => return Report::error(OWN, problem),
    };
    own::run(&repo, facts.as_deref(), own_home)
}

fn own_home() -> Result<PathBuf, String> {
    home_root(NAME, env!("CARGO_MANIFEST_DIR"))
}

fn parse_own(options: &[String]) -> Result<(String, Option<String>), String> {
    let mut repo = None;
    let mut facts = None;
    let mut i = 0;
    while i < options.len() {
        let key = options[i].as_str();
        let slot = match key {
            "--repo" => &mut repo,
            "--facts" => &mut facts,
            other => return Err(format!("own does not take {other}\n{USAGE}")),
        };
        let value = options.get(i + 1).ok_or_else(|| format!("{key} needs a value"))?;
        if slot.is_some() {
            return Err(format!("{key} is given more than once\n{USAGE}"));
        }
        *slot = Some(value.clone());
        i += 2;
    }
    let repo = repo.ok_or_else(|| format!("own needs --repo DIR\n{USAGE}"))?;
    plain_paths("repo", &[PathBuf::from(&repo)])?;
    if let Some(file) = &facts {
        plain_paths("facts", &[PathBuf::from(file)])?;
    }
    Ok((repo, facts))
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

/// The call and the git directories it may read.
fn parse_call(sub: &str, options: &[String]) -> Result<(Call, Vec<PathBuf>), String> {
    let subject = match sub {
        "ruff" | "pyright" | "biome" | "tsc" => "--target",
        "clippy" | "golangci-lint" => "--manifest",
        other => return Err(format!("unknown gate {other:?}\n{USAGE}")),
    };
    let (mut all, mut git_dirs) = (Vec::new(), Vec::new());
    let mut i = 0;
    while i < options.len() {
        let key = options[i].as_str();
        let list = match key {
            GIT_DIR_OPTION => &mut git_dirs,
            _ if key == subject => &mut all,
            _ => return Err(format!("{sub} does not take {key}\n{USAGE}")),
        };
        list.push(PathBuf::from(options.get(i + 1).ok_or_else(|| format!("{key} needs a value"))?));
        i += 2;
    }
    Ok((call_of(sub, all)?, git_dirs))
}

fn call_of(sub: &str, all: Vec<PathBuf>) -> Result<Call, String> {
    if matches!(sub, "ruff" | "pyright" | "biome" | "tsc") {
        if all.is_empty() {
            return Err(format!("{sub} needs at least one --target\n{USAGE}"));
        }
        return Ok(match sub {
            "ruff" => Call::Ruff { targets: all },
            "pyright" => Call::Pyright { targets: all },
            "biome" => Call::Biome { targets: all },
            _ => Call::Tsc { targets: all },
        });
    }
    if all.len() != 1 {
        return Err(format!("{sub} needs exactly one --manifest\n{USAGE}"));
    }
    if sub == "golangci-lint" {
        return Ok(Call::Golangci { manifest: all[0].clone() });
    }
    Ok(Call::Clippy { manifest: all[0].clone() })
}

/// The config of a linter run, with the sandbox always on. `--config <file>` gives the `lint_gate` section and, when it has
/// one, the `gate_sandbox` section; everything else comes from the home's config (`lint_gate_core::load`: config/home.json
/// merged with config/local.json, as security-gate does).
fn load_config(config_file: Option<&str>, git_dirs: Vec<PathBuf>) -> Result<Config, String> {
    let home = home_root(NAME, env!("CARGO_MANIFEST_DIR"))?;
    let (section, gate_sandbox) = load_sections(config_file, &home)?;
    let sandbox = Sandbox::from_sections(&gate_sandbox, &load::driver(&home)?, &home, git_dirs)?;
    Ok(sandbox.around(Config::from_section(&section, &load::quality(&home)?, &home)?))
}

/// The `lint_gate` and the `gate_sandbox` section.
fn load_sections(config_file: Option<&str>, home: &Path) -> Result<(Value, Value), String> {
    let Some(file) = config_file else {
        return Ok((load::section(home)?, load::gate_sandbox(home)?));
    };
    let all = read_json(Path::new(file))?;
    let section = all.get(SECTION).cloned().ok_or_else(|| format!("{file} has no {SECTION} section"))?;
    let gate_sandbox = all.get(SANDBOX_SECTION).cloned().map_or_else(|| load::gate_sandbox(home), Ok)?;
    Ok((section, gate_sandbox))
}

fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| format!("{}: can't read ({e})", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))
}
