//! `mutation-scan plan`: selects the text mutants to run for the changed lines that a coverage run executed.
//! Prints one JSON report on stdout and writes the plan to --out only on success.
//! Exit code: 0 pass, 2 error. The profiles and mutation_max come from the home (qg_langs.json, config/home.json).
//!
//! `mutation-scan run`: runs the plan's mutants with the language's test command in the gate sandbox, on the granted
//! worker slots, and prints one JSON report (results, counts, survivors). `--previous FILE` (an earlier `run` report)
//! keeps the results of mutants whose file content and mutant are unchanged (survivors always run again). Exit code: 0 no survivor, 1 survivors
//! (block), 2 error (never a pass), 3 skipped (the language has no usable test command).

use mutation_scan_core::config::{self, RunLimits};
use mutation_scan_core::outcome::Outcome;
use mutation_scan_core::report::{self, Verdict};
use mutation_scan_core::reuse;
use mutation_scan_core::scan::{self, Baseline, HomeConfig, Machine, Run, Setup, Stop, SystemClock};
use mutation_scan_core::{home_root, input, plan};
use std::env;
use std::path::PathBuf;
use std::process::ExitCode;

const USAGE: &str = "usage: mutation-scan plan --repo <dir> --facts <file> --coverage <file> --out <file>";
/// The options of `plan`, each taking one value and given at most once.
const FLAGS: [&str; 4] = ["--repo", "--facts", "--coverage", "--out"];

const RUN_USAGE: &str = "usage: mutation-scan run --plan <file> --repo <dir> --language <name> --seconds <number> --workers <count> [--previous <file>] [--contexts-dir <dir>]";
/// The options of `run`, each taking one value and given at most once; `--previous` is optional.
const RUN_FLAGS: [&str; 7] = ["--plan", "--repo", "--language", "--seconds", "--workers", "--previous", "--contexts-dir"];
/// The helper of a pytest-contexts selection, under the home's hooks/lib (the project's Python runs it).
const CONTEXTS_HELPER: &str = "hooks/lib/qg_cov_contexts.py";

struct Options {
    repo: PathBuf,
    facts: PathBuf,
    coverage: PathBuf,
    out: PathBuf,
}

struct RunOptions {
    plan: PathBuf,
    repo: PathBuf,
    language: String,
    baseline: Baseline,
    previous: Option<PathBuf>,
    contexts: Option<PathBuf>,
}

fn main() -> ExitCode {
    // nosemgrep: args — the CLI intentionally parses argv; it is not used to make a security decision.
    let args: Vec<String> = env::args().skip(1).collect();
    if args.first().map(String::as_str) == Some("run") {
        let (verdict, document) = run_command(&args[1..]);
        println!("{document}");
        return ExitCode::from(verdict.exit_code());
    }
    match plan_command(&args) {
        Ok(reason) => {
            println!("{}", report::pass(&reason));
            ExitCode::SUCCESS
        }
        Err(problem) => {
            println!("{}", report::error(&problem));
            ExitCode::from(2)
        }
    }
}

/// The plan, then its file. The reason is the one-line summary of the pass report.
fn plan_command(args: &[String]) -> Result<String, String> {
    let options = parse(args)?;
    let home = home_root(env!("CARGO_MANIFEST_DIR"))?;
    let profiles = config::profiles(&home)?;
    let mutation_max = config::mutation_max(&home, &options.repo)?;
    let inputs = plan::Inputs {
        repo: &options.repo,
        facts: &options.facts,
        coverage: &options.coverage,
        profiles: &profiles,
        mutation_max,
    };
    let plan = plan::plan(&inputs)?;
    plan::write_out(&plan, &options.out)?;
    Ok(format!(
        "{} of {} mutants selected from {} candidate lines, {} notes",
        plan.counts.selected,
        plan.counts.candidates,
        plan.counts.lines,
        plan.notes.len()
    ))
}

fn parse(args: &[String]) -> Result<Options, String> {
    let Some((sub, rest)) = args.split_first() else {
        return Err(USAGE.into());
    };
    if sub != "plan" {
        return Err(format!("unknown subcommand {sub:?}\n{USAGE}"));
    }
    let mut values: [Option<PathBuf>; 4] = [None, None, None, None];
    let mut i = 0;
    while i < rest.len() {
        let Some(slot) = FLAGS.iter().position(|flag| *flag == rest[i]) else {
            return Err(format!("unknown option {:?}\n{USAGE}", rest[i]));
        };
        if values[slot].is_some() {
            return Err(format!("{} is given more than once\n{USAGE}", FLAGS[slot]));
        }
        let value = rest.get(i + 1).ok_or_else(|| format!("{} needs a value", FLAGS[slot]))?;
        values[slot] = Some(PathBuf::from(value));
        i += 2;
    }
    match values {
        [Some(repo), Some(facts), Some(coverage), Some(out)] => Ok(Options {
            repo,
            facts,
            coverage,
            out,
        }),
        _ => Err(format!("plan needs --repo, --facts, --coverage and --out\n{USAGE}")),
    }
}

/// The run: the verdict and the one JSON report it prints.
fn run_command(args: &[String]) -> (Verdict, serde_json::Value) {
    let options = match parse_run(args) {
        Ok(options) => options,
        Err(problem) => return (Verdict::Error, report::run_document(Verdict::Error, "", &[problem], &[])),
    };
    match run_scan(&options) {
        Ok(run) => {
            let judged = &run.judged;
            let total = judged.len();
            let survived = judged.iter().filter(|item| item.outcome == Outcome::Survived).count();
            let (verdict, reason) = if survived == 0 {
                (Verdict::Pass, format!("no mutant survived, of {total} judged"))
            } else {
                (Verdict::Block, format!("{survived} of {total} mutants survived the tests"))
            };
            (verdict, report::run_document_with(verdict, &reason, &[], judged, &run.fallbacks))
        }
        Err(Stop::Skipped(reason)) => (Verdict::Skipped, report::run_document(Verdict::Skipped, &reason, &[], &[])),
        Err(Stop::Error(problem)) => (Verdict::Error, report::run_document(Verdict::Error, "", &[problem], &[])),
    }
}

/// Reads the home, the plan and the previous results, then runs the selected mutants of the language on the repo.
fn run_scan(options: &RunOptions) -> Result<Run, Stop> {
    let home_dir = home_root(env!("CARGO_MANIFEST_DIR")).map_err(Stop::Error)?;
    let home = HomeConfig::load(&home_dir).map_err(Stop::Error)?;
    let limits: RunLimits = config::run_limits(&home_dir).map_err(Stop::Error)?;
    let mutants = input::read_plan(&options.plan).map_err(Stop::Error)?;
    let previous = match &options.previous {
        Some(path) => reuse::read(path).map_err(Stop::Error)?,
        None => Vec::new(),
    };
    let helper = home_dir.join(CONTEXTS_HELPER);
    let machine = Machine::system();
    let execute = scan::sandboxed(&home);
    let setup = Setup {
        home: &home,
        limits: &limits,
        machine: &machine,
        execute: &execute,
    };
    let extras = scan::Extras {
        contexts: options.contexts.as_deref(),
        previous: &previous,
        helper: Some(helper.as_path()),
    };
    let mut clock = SystemClock::start();
    scan::run_with(&setup, &options.repo, &options.language, &mutants, options.baseline, &mut clock, &extras)
}

fn parse_run(args: &[String]) -> Result<RunOptions, String> {
    let mut values: [Option<&str>; 7] = [None; 7];
    let mut i = 0;
    while i < args.len() {
        let Some(slot) = RUN_FLAGS.iter().position(|flag| *flag == args[i]) else {
            return Err(format!("unknown option {:?}\n{RUN_USAGE}", args[i]));
        };
        if values[slot].is_some() {
            return Err(format!("{} is given more than once\n{RUN_USAGE}", RUN_FLAGS[slot]));
        }
        let value = args
            .get(i + 1)
            .ok_or_else(|| format!("{} needs a value", RUN_FLAGS[slot]))?;
        values[slot] = Some(value.as_str());
        i += 2;
    }
    let [plan, repo, language, seconds, workers, previous, contexts] = values;
    let (Some(plan), Some(repo), Some(language), Some(seconds), Some(workers)) = (plan, repo, language, seconds, workers) else {
        return Err(format!("run needs --plan, --repo, --language, --seconds and --workers\n{RUN_USAGE}"));
    };
    let seconds: f64 = seconds
        .parse::<f64>()
        .ok()
        .filter(|n| n.is_finite() && *n >= 0.0)
        .ok_or_else(|| format!("--seconds must be a number of 0 or more, got {seconds:?}"))?;
    let workers: u64 = workers
        .parse::<u64>()
        .ok()
        .filter(|n| *n >= 1)
        .ok_or_else(|| format!("--workers must be a whole number of 1 or more, got {workers:?}"))?;
    Ok(RunOptions {
        plan: PathBuf::from(plan),
        repo: PathBuf::from(repo),
        language: language.to_string(),
        baseline: Baseline { seconds, workers },
        previous: previous.map(PathBuf::from),
        contexts: contexts.map(PathBuf::from),
    })
}
