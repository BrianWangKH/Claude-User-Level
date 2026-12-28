//! `coverage-gate`: runs one language's coverage command and prints one JSON report on stdout.
//! Usage: coverage-gate --repo <dir> --language <name> --out <file> [--path <changed file>]...
//! Exit code: 0 pass (the normalized report is written to --out; a language with a test command but no coverage command
//! only runs its tests, and that pass has `measured` false and writes no --out), 1 block (the tests failed), 2 error (never
//! a pass), 3 skipped (the language has no test command, or its tool is not on PATH). The profile is `languages.<name>` of <dir>/.claude/quality-gates.json
//! over the home toolchain profile; the home values come from config/home.json with config/local.json over it.
//!
//! coverage-gate --seccomp-exec <bwrap command line> is no coverage run: it is how the Python gates
//! (`qg_common.sandboxLine`) get the seccomp filter of the gate sandbox. The process becomes the configured
//! bwrap with the filter added (`sandbox::exec_with_filter`), so the exit code and the output are bwrap's. When it can't,
//! nothing has run: the reason goes to stderr and the exit code is 126. `--for <path>` before the line asks for the filter
//! of another sandbox that shares the gates' (`driver/opencode_sandbox.py`: `opencode`), with the differences
//! `gate_sandbox` names for it. The caller outside the sandbox chooses the path; nothing inside can.

use coverage_gate_core::{home, load_start, measure, normalized_json, sandbox, HomeConfig, ProcessRunner, Report, Request, Status};
use std::convert::Infallible;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const USAGE: &str = "usage: coverage-gate --repo <dir> --language <name> --out <file> [--output-log <file>] [--contexts-out <file>] [--path <changed file>]...";
/// This program's file name in the installed layout (`<home>/hooks/bin/<name>`), by which it finds its home. Not the
/// `gate` of its report, which is `coverage`.
const BINARY: &str = "coverage-gate";
/// The first argument that asks for the sandbox start instead of a coverage run.
const SECCOMP_EXEC: &str = "--seccomp-exec";
/// Before the bwrap line: the filter is the one of the path named next.
const FOR_PATH: &str = "--for";
/// The shell's code for a program that can't be executed, which `gate_sandbox.not_started_exit_codes` lists.
const NOT_STARTED: u8 = 126;

/// The parsed command line. `output_log` is the file the whole output of a red run, or of a run whose exit code is no
/// result, goes to: --output-log, else --out with `.output.log` appended.
struct Call {
    repo: PathBuf,
    language: String,
    out: PathBuf,
    output_log: PathBuf,
    contexts_out: Option<PathBuf>,
    paths: Vec<String>,
}

fn main() -> ExitCode {
    // nosemgrep: args — the CLI intentionally parses argv; it is not used to make a security decision.
    let mut args: Vec<String> = env::args().skip(1).collect();
    if args.first().is_some_and(|first| first == SECCOMP_EXEC) {
        return seccomp_exec(args.split_off(1));
    }
    let report = execute(&args);
    println!("{}", report.to_json());
    ExitCode::from(report.status.exit_code())
}

fn execute(args: &[String]) -> Report {
    let call = match parse(args) {
        Ok(call) => call,
        Err(problem) => return Report::error(problem),
    };
    let config = match home::home_root(BINARY, env!("CARGO_MANIFEST_DIR"))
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
        contexts_out: call.contexts_out,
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

/// Becomes the bwrap of `args` (`[--for <path>] <bwrap line>`) under the seccomp filter; returns only when that failed.
fn seccomp_exec(args: Vec<String>) -> ExitCode {
    let Err(problem) = home::home_root(BINARY, env!("CARGO_MANIFEST_DIR")).and_then(|root| start_filtered(args, &root));
    eprintln!("{BINARY} {SECCOMP_EXEC}: {problem}");
    ExitCode::from(NOT_STARTED)
}

fn start_filtered(mut args: Vec<String>, root: &Path) -> Result<Infallible, String> {
    if args.first().is_none_or(|first| first != FOR_PATH) {
        return sandbox::exec_with_filter(args, &load_start(root, None)?);
    }
    let path = args.get(1).ok_or_else(|| format!("{FOR_PATH} needs the name of a path"))?;
    let settings = load_start(root, Some(path))?;
    sandbox::exec_with_filter(args.split_off(2), &settings)
}

fn write_out(out: &Path, cover: &coverage_gate_core::Coverage) -> Result<(), String> {
    let text = normalized_json(cover)?;
    fs::write(out, text).map_err(|e| format!("{} can't be written ({e})", out.display()))
}

/// Reads the options: --repo, --language and --out once each (required), --output-log once (optional), --path any number
/// of times.
fn parse(args: &[String]) -> Result<Call, String> {
    let (mut repo, mut language, mut out, mut output_log) = (None, None, None, None);
    let mut contexts_out = None;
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
            "--contexts-out" => set_once(&mut contexts_out, flag, value)?,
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
        contexts_out: contexts_out.map(PathBuf::from),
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
