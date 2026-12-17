//! `coverage-gate`: runs one language's coverage command and prints one JSON report on stdout.
//! Usage: coverage-gate --repo <dir> --language <name> --out <file> [--path <changed file>]...
//! Exit code: 0 pass (the normalized report is written to --out; a language with a test command but no coverage command
//! only runs its tests, and that pass has `measured` false and writes no --out), 1 block (the tests failed), 2 error (never
//! a pass), 3 skipped (the language has no test command, or its tool is not on PATH). The profile is `languages.<name>` of <dir>/.claude/quality-gates.json
//! over the home toolchain profile; the home values come from config/home.json with config/local.json over it.

use coverage_gate_core::{home, measure, normalized_json, HomeConfig, ProcessRunner, Report, Request, Status};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const NAME: &str = "coverage";
const USAGE: &str = "usage: coverage-gate --repo <dir> --language <name> --out <file> [--output-log <file>] [--path <changed file>]...";

/// The parsed command line. `output_log` is the file a red run's whole output goes to: --output-log, else --out with
/// `.output.log` appended.
struct Call {
    repo: PathBuf,
    language: String,
    out: PathBuf,
    output_log: PathBuf,
    paths: Vec<String>,
}

fn main() -> ExitCode {
    // nosemgrep: args — the CLI intentionally parses argv; it is not used to make a security decision.
    let args: Vec<String> = env::args().skip(1).collect();
    let report = execute(&args);
    println!("{}", report.to_json());
    ExitCode::from(report.status.exit_code())
}

fn execute(args: &[String]) -> Report {
    let call = match parse(args) {
        Ok(call) => call,
        Err(problem) => return Report::error(problem),
    };
    let config = match home::home_root(NAME, env!("CARGO_MANIFEST_DIR"))
        .and_then(|root| HomeConfig::load(&root))
    {
        Ok(config) => config,
        Err(problem) => return Report::error(problem),
    };
    let request = Request {
        repo: call.repo,
        language: call.language,
        paths: call.paths,
        output_log: Some(call.output_log),
    };
    let measured = measure(&config, &request, &ProcessRunner);
    let (seconds, workers) = (measured.report.seconds, measured.report.workers);
    match measured.cover {
        Some(cover) if measured.report.status == Status::Pass => match write_out(&call.out, &cover) {
            Ok(()) => measured.report,
            Err(problem) => Report { seconds, workers, ..Report::error(problem) },
        },
        _ => measured.report,
    }
}

fn write_out(out: &Path, cover: &coverage_gate_core::Coverage) -> Result<(), String> {
    let text = normalized_json(cover)?;
    fs::write(out, text).map_err(|e| format!("{} can't be written ({e})", out.display()))
}

/// Reads the options: --repo, --language and --out once each (required), --output-log once (optional), --path any number
/// of times.
fn parse(args: &[String]) -> Result<Call, String> {
    let (mut repo, mut language, mut out, mut output_log) = (None, None, None, None);
    let mut paths = Vec::new();
    let mut i = 0;
    while i < args.len() {
        let flag = args[i].as_str();
        let value = args
            .get(i + 1)
            .ok_or_else(|| format!("{flag} needs a value\n{USAGE}"))?;
        match flag {
            "--repo" => set_once(&mut repo, flag, value)?,
            "--language" => set_once(&mut language, flag, value)?,
            "--out" => set_once(&mut out, flag, value)?,
            "--output-log" => set_once(&mut output_log, flag, value)?,
            "--path" => paths.push(value.clone()),
            other => return Err(format!("unknown option {other:?}\n{USAGE}")),
        }
        i += 2;
    }
    let required = |slot: Option<String>, flag: &str| slot.ok_or_else(|| format!("{flag} is required\n{USAGE}"));
    let out = required(out, "--out")?;
    let output_log = output_log.unwrap_or_else(|| format!("{out}.output.log"));
    Ok(Call {
        repo: PathBuf::from(required(repo, "--repo")?),
        language: required(language, "--language")?,
        out: PathBuf::from(out),
        output_log: PathBuf::from(output_log),
        paths,
    })
}

fn set_once(slot: &mut Option<String>, flag: &str, value: &str) -> Result<(), String> {
    if slot.is_some() {
        return Err(format!("{flag} is given more than once; it takes one value\n{USAGE}"));
    }
    *slot = Some(value.to_string());
    Ok(())
}
