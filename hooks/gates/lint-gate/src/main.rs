//! `lint-gate`: runs one linter per subcommand and prints one JSON report on stdout.
//! Exit code: 0 pass, 1 block, 2 error, 3 skipped (the tool is not installed or its environment is missing: nothing was
//! checked, and the report's warnings say what). Config: `--config <file>` (a JSON file with a `lint_gate` section),
//! else the home it runs from: the home of an installed executable (`<home>/hooks/bin/lint-gate`, which must hold
//! `config/home.json`), or the source tree's `config/home.json` when run from the source.

use gate_runner_core::home::home_root;
use gate_runner_core::report::Report;
use gate_runner_core::runner::ProcessRunner;
use lint_gate_core::config::Config;
use lint_gate_core::skip::repo_root;
use lint_gate_core::{biome, clippy, golangci, load, own, plain_paths, pyright, ruff, tsc, Context, Outcome};
use serde_json::Value;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const NAME: &str = "lint-gate";
const SECTION: &str = "lint_gate";
const OWN: &str = "own";
const USAGE: &str = "usage: lint-gate [--config <file>] (ruff|pyright|biome|tsc) --target <path>... | \
clippy --manifest <Cargo.toml> | golangci-lint --manifest <go.mod> | own --repo <dir> [--facts <file>]";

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
    let outcome = execute(&args);
    println!("{}", outcome.to_json());
    // The codes are 0 (pass), 1 (block), 2 (error) and the configured skip code; anything outside a byte is an error (2),
    // never a silent wrap.
    ExitCode::from(u8::try_from(outcome.exit_code()).unwrap_or(2))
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
    let call = match parse_call(sub, options) {
        Ok(call) => call,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let home = match home_root(NAME, env!("CARGO_MANIFEST_DIR")) {
        Ok(home) => home,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let section = match load_section(config_file.as_deref(), &home) {
        Ok(section) => section,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let quality = match load::quality(&home) {
        Ok(quality) => quality,
        Err(problem) => return Report::error(sub, problem).into(),
    };
    let config = match Config::from_section(&section, &quality, &home) {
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
        Call::Ruff { targets } => ruff::run(&ctx, &targets),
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

fn parse_call(sub: &str, options: &[String]) -> Result<Call, String> {
    let allowed: &[&str] = match sub {
        "ruff" | "pyright" | "biome" | "tsc" => &["--target"],
        "clippy" | "golangci-lint" => &["--manifest"],
        other => return Err(format!("unknown gate {other:?}\n{USAGE}")),
    };
    let mut values: Vec<(String, String)> = Vec::new();
    let mut i = 0;
    while i < options.len() {
        let key = options[i].as_str();
        if !allowed.contains(&key) {
            return Err(format!("{sub} does not take {key}\n{USAGE}"));
        }
        let value = options.get(i + 1).ok_or_else(|| format!("{key} needs a value"))?;
        values.push((key.to_string(), value.clone()));
        i += 2;
    }
    let all: Vec<PathBuf> = values
        .iter()
        .filter(|(k, _)| k == "--target" || k == "--manifest")
        .map(|(_, v)| PathBuf::from(v))
        .collect();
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

/// The `lint_gate` section: from `--config <file>` (its `lint_gate` key), else the home's config through
/// `lint_gate_core::load` (config/home.json merged with config/local.json, as security-gate does).
fn load_section(config_file: Option<&str>, home: &Path) -> Result<Value, String> {
    match config_file {
        Some(file) => {
            let path = Path::new(file);
            let all = read_json(path)?;
            all.get(SECTION)
                .cloned()
                .ok_or_else(|| format!("{} has no {SECTION} section", path.display()))
        }
        None => load::section(home),
    }
}

fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| format!("{}: can't read ({e})", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))
}
