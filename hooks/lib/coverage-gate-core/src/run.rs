//! One coverage run (qg_common.measureCoverage, mapped to the verdicts of the gate). The coverage command runs in its
//! cwd through the shared runner, with the report and coverage data in a fresh temporary directory (removed at the end).
//! Verdict by exit code: 0 passes; a code in failed_exit_codes is a test failure (block); any other code, a
//! start failure or a signal is no result (error). A block and an error of an unlisted code write the command's whole
//! output to the request's output log, which lives outside the run directory; the error's message also shows the
//! output's last lines. On a pass the report file is read and parsed: LCOV, or a Go coverprofile
//! with coverage_format "gocover" (qg_common.parseLcov, parseGoCover).
//! A profile with a test command but no coverage command runs only the test command, through the same sandbox and
//! verdicts: a pass or a block with no coverage map (measured false, no --out file). A profile with coverage but no test
//! command is skipped, as before (test is only a presence condition: it is never run next to a coverage command).
//! Skipped when the language has no test command (with or without coverage), or its tool name is not on PATH.

use crate::config::HomeConfig;
use crate::failures;
use crate::paths;
use crate::placeholders::{self, CHANGED_DIRS, REPORT_DIR};
use crate::profile::{self, Profile, CONFIG_FILE};
use crate::report::Report;
use crate::text::normpath;
use crate::tools::ToolError;
use crate::coverage::{parse_go_cover, parse_lcov, Coverage};
use gate_runner_core::ledger::parse::MEMINFO;
use gate_runner_core::ledger::{Grant, Ledger, LedgerError, Reservation, SystemClock};
use gate_runner_core::runner::{Invocation, Output, RunError, Runner};
use gate_runner_core::sandbox::{run_sandboxed_keeping, Policy, Unfinished};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

/// The field of the worker count (qg_common.WORKERS_TOKEN).
const WORKERS: &str = "workers";

/// The machine a worker grant is taken from: the ledger's meminfo file, and the CPU count the grant may use (None: the
/// CPUs this process may use, as Python's grant). Production reads /proc/meminfo; tests point it at a fake file.
pub struct Machine {
    pub meminfo: PathBuf,
    pub cpus: Option<u64>,
}

impl Machine {
    pub fn system() -> Machine {
        Machine { meminfo: PathBuf::from(MEMINFO), cpus: None }
    }
}

/// One call: the repo, the language's name, its changed repo-relative paths (they fill {changed_dirs}), and the file the
/// whole output of a red run, or of a run whose exit code is no result, is written to (None: the message says the
/// output is not kept).
#[derive(Clone, Debug)]
pub struct Request {
    pub repo: PathBuf,
    pub language: String,
    pub paths: Vec<String>,
    pub output_log: Option<PathBuf>,
    pub contexts_out: Option<PathBuf>,
}

/// The report, and the coverage map when the run passed.
pub struct Measured {
    pub report: Report,
    pub cover: Option<Coverage>,
}

/// Why a run stopped before a pass: skipped (no tool), a test failure, or an error. `?` on a String is an error.
enum Stop {
    Skipped(String),
    Block(String),
    Error(String),
}

impl From<String> for Stop {
    fn from(problem: String) -> Stop {
        Stop::Error(problem)
    }
}

/// Measures the coverage of one language in `request.repo`. The report carries the timing of the coverage command when
/// it ran (Report::timed); a skip or an error before the run has none.
pub fn measure(home: &HomeConfig, request: &Request, runner: &dyn Runner) -> Measured {
    let execute = |invocation: &Invocation, policy: &Policy| {
        run_sandboxed_keeping(runner, invocation, None, &home.sandbox, policy)
    };
    measure_on(home, request, &Machine::system(), &execute)
}

/// `measure` with the machine the grant is taken from and the sandboxed run given: production passes Machine::system and
/// run_sandboxed; a test passes a fake meminfo and a recording run, so no bwrap is needed.
pub fn measure_on(
    home: &HomeConfig,
    request: &Request,
    machine: &Machine,
    execute: &dyn Fn(&Invocation, &Policy) -> Result<Output, Unfinished>,
) -> Measured {
    let mut ran = None;
    let measured = match run(home, request, machine, execute, &mut ran) {
        Ok(measured) => measured,
        Err(Stop::Skipped(reason)) => Measured { report: Report::skipped(reason), cover: None },
        Err(Stop::Block(reason)) => Measured { report: Report::block(reason), cover: None },
        Err(Stop::Error(problem)) => Measured { report: Report::error(problem), cover: None },
    };
    match ran {
        Some((seconds, workers)) => Measured { report: measured.report.timed(seconds, workers), cover: measured.cover },
        None => measured,
    }
}

/// `ran` gets (wall-clock seconds, worker count) once the coverage command has been started and has ended or been
/// killed: nothing is set for a skip or for an error before the start.
fn run(
    home: &HomeConfig,
    request: &Request,
    machine: &Machine,
    execute: &dyn Fn(&Invocation, &Policy) -> Result<Output, Unfinished>,
    ran: &mut Option<(f64, u32)>,
) -> Result<Measured, Stop> {
    let lang = request.language.as_str();
    if lang.is_empty() || !lang.chars().all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_') {
        return Err(Stop::Error(format!("language {lang:?} is not a plain name (letters, digits, - and _)")));
    }
    let repo = paths::absolute(&request.repo)?;
    let languages = profile::repo_languages(Path::new(&repo))?;
    let loaded = profile::load(home, &languages, lang)?;
    let (coverage, test) = (loaded.argv("coverage")?, loaded.argv("test")?);
    if test.is_none() {
        return Err(Stop::Skipped(no_commands_reason(lang, coverage.is_none(), true)));
    }
    let profile = loaded.resolve(&home.tools).map_err(tool_stop)?;
    let cwd = paths::join_absolute(&repo, &profile.text("cwd")?.unwrap_or_default());
    let stage = Stage {
        home,
        machine,
        execute,
        profile: &profile,
        lang,
        repo,
        cwd,
        paths: request.paths.clone(),
        output_log: request.output_log.clone(),
        dir: RunDir::make(lang)?,
    };
    match coverage {
        Some(_) => run_coverage(&stage, ran, request.contexts_out.as_deref()),
        None => run_tests(&stage, ran),
    }
}

/// What one run of a language needs besides its command: the config, the machine and the sandboxed run, the profile, the
/// repo and its cwd, the requested paths, and the run directory (removed when the run ends).
struct Stage<'a> {
    home: &'a HomeConfig,
    machine: &'a Machine,
    execute: &'a dyn Fn(&Invocation, &Policy) -> Result<Output, Unfinished>,
    profile: &'a Profile,
    lang: &'a str,
    repo: String,
    cwd: String,
    paths: Vec<String>,
    output_log: Option<PathBuf>,
    dir: RunDir,
}

/// The coverage run: the coverage command, then the report it wrote, read and parsed into the coverage map (a pass).
fn run_coverage(stage: &Stage, ran: &mut Option<(f64, u32)>, contexts: Option<&Path>) -> Result<Measured, Stop> {
    let profile = stage.profile;
    let mut coverage = profile.argv("coverage")?.unwrap_or_default();
    profile.check_report_shape(&coverage)?;
    let derives = derives_targets(&coverage)?;
    if contexts.is_some() {
        coverage.push("--cov-context=test".into());
        coverage.push(format!("--rootdir={}", stage.cwd));
    }
    run_command(stage, "coverage", &coverage, ran)?;
    let Some(path) = report_path(profile, &stage.dir.report_file, &stage.dir.report_dir)? else {
        return Err(Stop::Error(format!("the coverage command of {} wrote no report file", stage.lang)));
    };
    let text = fs::read_to_string(&path).map_err(|e| format!("{}: can't be read ({e})", path.display()))?;
    let cover = parse(profile, &text, &stage.repo, &stage.cwd)?;
    if let Some(dest) = contexts {
        // The sandbox cannot write the destination. Failure to export only costs a fresh baseline.
        let source = stage.dir.out().join(format!(".coverage-{}", stage.lang));
        if let Err(error) = save_contexts(&source, dest) {
            eprintln!("coverage contexts unavailable: {error}");
        }
    }
    let reason = format!("the coverage command passed and its report lists {} file(s)", cover.len());
    let report = Report::pass(reason).covered(missing_paths(&cover, &stage.paths), derives);
    Ok(Measured { report, cover: Some(cover) })
}

fn save_contexts(source: &Path, dest: &Path) -> std::io::Result<()> {
    if !fs::symlink_metadata(source)?.is_file() {
        return Err(std::io::Error::other("expected regular coverage data"));
    }
    let mut input = fs::File::open(source)?;
    let mut output = fs::File::create_new(dest)?;
    if let Err(error) = std::io::copy(&mut input, &mut output) {
        let _ = fs::remove_file(dest);
        return Err(error);
    }
    Ok(())
}

/// The test-only run (the profile has a test command and no coverage command): the test command runs as the coverage
/// command does, and its verdict is a pass or a block with no coverage map (measured false, no --out file). No report is
/// read. An error (cannot start, timeout, unlisted exit code) stays an error, from run_command.
fn run_tests(stage: &Stage, ran: &mut Option<(f64, u32)>) -> Result<Measured, Stop> {
    let test = stage.profile.argv("test")?.unwrap_or_default();
    match run_command(stage, "test", &test, ran) {
        Ok(()) => {
            let reason = format!("no coverage command for {}: only its test command ran, and it passed", stage.lang);
            Ok(Measured { report: Report::pass(reason).tests_only(), cover: None })
        }
        Err(Stop::Block(reason)) => Ok(Measured { report: Report::block(reason).tests_only(), cover: None }),
        Err(stop) => Err(stop),
    }
}

/// Runs `argv`, the command of `key` ("coverage" or "test"), once in the run directory. Ok on exit 0. A code the profile
/// lists in failed_exit_codes is a block; any other code, a timeout, a start failure or a signal is an error. A block
/// and an error of an unlisted code keep the whole output in the output log (keep_output). The worker grant is held
/// while the command runs, also when it failed.
fn run_command(stage: &Stage, key: &str, argv: &[String], ran: &mut Option<(f64, u32)>) -> Result<(), Stop> {
    let (home, lang) = (stage.home, stage.lang);
    let out = stage.dir.out();
    let changed = paths::changed_dirs(&stage.repo, &stage.cwd, &stage.paths)?;
    let (workers, held) = take_workers(home, stage.machine, uses_workers(argv)?)?;
    let fields = run_fields(&stage.repo, &stage.dir.report_file, &stage.dir.report_dir, workers);
    let expanded = placeholders::expand_argv(argv, &fields, &changed)?;
    let Some((program, args)) = expanded.split_first() else {
        return Err(Stop::Error(format!("languages.{lang}.{key} is an empty command")));
    };
    let invocation = Invocation {
        program: PathBuf::from(program),
        args: args.to_vec(),
        env: command_env(home, stage.profile, &fields, out, lang)?,
        timeout: None,
        inherit_env: home.env_pass.clone(),
        spawn_retries: home.spawn_retries,
        working_dir: Some(PathBuf::from(&stage.cwd)),
        stdout_file: None,
    };
    // Python's measureCoverage: the repo (the root, also the scratch copy's root) and the run directory are writable,
    // nothing else; the repo is the root, so there is no separate readable tree. The command's /tmp is a directory of
    // the run (Python's commandTmp, which lives under the root's .hook-only instead) and goes with the run directory.
    let policy = Policy {
        writable: vec![PathBuf::from(&stage.repo), out.to_path_buf()],
        readable: vec![],
        protect: vec![],
        tmp_dir: Some(out.join("tmp")),
        list_root_only: false,
    };
    let started = Instant::now();
    let result = (stage.execute)(&invocation, &policy);
    *ran = Some((started.elapsed().as_secs_f64(), workers));
    drop(held); // the grant lasts for the command's run (qg_common.runGranted's with-block), also when it failed
    let output = result.map_err(|unfinished| unfinished_stop(stage, unfinished, key))?;
    match output.exit_code {
        0 => {
            remove_stale_log(stage.output_log.as_deref())?;
            Ok(())
        }
        code if stage.profile.failed_codes()?.contains(&code) => {
            let whole = format!("{}{}", output.stdout, output.stderr);
            Err(Stop::Block(failed_reason(stage, key, code, &whole)?))
        }
        // No result, but the output says why (pytest's INTERNALERROR traceback): it is kept as a red run's is.
        code => Err(Stop::Error(no_result_reason(stage, key, code, &output))),
    }
}

/// The message of a red run: the failed tests (failures.rs, the language's two patterns) and the file the whole output is
/// written to. A file that cannot be written is an error that keeps the listing: a red run is never left unexplained.
fn failed_reason(stage: &Stage, key: &str, code: i32, output: &str) -> Result<String, Stop> {
    let profile = stage.profile;
    let failed = failures::failed_tests(
        output,
        profile.text("failed_test_pattern")?.as_deref(),
        profile.text("failed_count_pattern")?.as_deref(),
    )?;
    let head = format!("the {key} command exited {code}: its tests failed\n{}", failures::listing(&failed, stage.home.reason_max_chars));
    match keep_output(stage, output) {
        Ok(line) => Ok(format!("{head}\n{line}")),
        Err(line) => Err(Stop::Error(format!("{head}\n{line}"))),
    }
}

/// The message of a run whose exit code is neither 0 nor listed in failed_exit_codes: the old first line, the last
/// lines of the output (failures::tail, quality.error_tail_chars) and the file the whole output is written to, the
/// output log a red run uses. It stays an error whether or not that file can be written.
fn no_result_reason(stage: &Stage, key: &str, code: i32, output: &Output) -> String {
    let lang = stage.lang;
    let head = format!(
        "the {key} command exited {code}, which languages.{lang}.failed_exit_codes does not list: \
         only exit 0 is a result"
    );
    format!("{head}\n{}", diagnostics(stage, output))
}

/// The lines an error adds for a run's output: its last lines (failures::tail, quality.error_tail_chars) and the
/// output log that keeps stdout then stderr whole (keep_output), or why it is not kept.
fn diagnostics(stage: &Stage, output: &Output) -> String {
    let whole = format!("{}{}", output.stdout, output.stderr);
    // The log first: the whole output is kept whatever the summary step does.
    let line = keep_output(stage, &whole).unwrap_or_else(|line| line);
    let summary = match failures::tail(&whole, stage.home.error_tail_chars) {
        tail if tail.is_empty() => "the command printed nothing".to_string(),
        tail => format!("last lines of the output:\n{tail}"),
    };
    format!("{summary}\n{line}")
}

/// Writes the whole output of a run to the request's output log. Ok: the message line naming the file (or saying no
/// path was given); Err: the line saying the file can't be written.
/// The output is text: the shared runner decodes it lossily (invalid UTF-8 becomes U+FFFD), so the log is no byte copy.
fn keep_output(stage: &Stage, output: &str) -> Result<String, String> {
    let Some(path) = &stage.output_log else {
        return Ok("full output not kept: no output log path was given".to_string());
    };
    match fs::write(path, output) {
        Ok(()) => Ok(format!("full output: {}", path.display())),
        Err(error) => Err(format!("the full output can't be written to {} ({error})", path.display())),
    }
}

/// Removes the output log of an earlier red run: a pass leaves none behind. A log that is not there is nothing to remove.
fn remove_stale_log(path: Option<&Path>) -> Result<(), Stop> {
    let Some(path) = path else { return Ok(()) };
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(Stop::Error(format!("{} can't be removed ({error})", path.display()))),
    }
}

/// The requested paths the coverage map has no entry for: sorted, without repeats, each as requested (the map's keys
/// and the requested paths are repo-relative; a requested path is compared normalized, as the report's keys are).
pub fn missing_paths(cover: &Coverage, paths: &[String]) -> Vec<String> {
    let missing: BTreeSet<String> = paths.iter().filter(|path| !cover.contains_key(&normpath(path))).cloned().collect();
    missing.into_iter().collect()
}

/// Whether the coverage command takes its targets from the changed files: one of its items holds {changed_dirs}, the
/// field the command's argv expands per directory (Python's qg_common.derivesTargets, which reads the coverage key only).
pub fn derives_targets(coverage: &[String]) -> Result<bool, String> {
    uses_field(coverage, CHANGED_DIRS)
}

fn no_commands_reason(lang: &str, no_coverage: bool, no_test: bool) -> String {
    let missing: Vec<&str> = [(no_coverage, "coverage"), (no_test, "test")]
        .iter()
        .filter(|(missing, _)| *missing)
        .map(|(_, key)| *key)
        .collect();
    format!(
        "no {} command for {lang}: neither the home toolchain profile (config/home.json toolchains) nor languages.{lang} in {CONFIG_FILE} gives one",
        missing.join(" or ")
    )
}

fn tool_stop(error: ToolError) -> Stop {
    match error {
        ToolError::NotOnPath(message) => Stop::Skipped(message),
        ToolError::Problem(message) => Stop::Error(message),
    }
}

/// The error of a run with no result (run_problem). A bwrap run that ended without one (the program didn't start by
/// the not-started codes or patterns, or bwrap did not report its end) still has output: it is kept as an unlisted
/// exit's is (diagnostics). The verdict stays the runner's error.
fn unfinished_stop(stage: &Stage, unfinished: Unfinished, key: &str) -> Stop {
    let problem = run_problem(unfinished.error, key);
    match unfinished.output {
        Some(output) => Stop::Error(format!("{problem}\n{}", diagnostics(stage, &output))),
        None => Stop::Error(problem),
    }
}

fn run_problem(error: RunError, key: &str) -> String {
    match error {
        RunError::Timeout => format!("the {key} command timed out and was killed"),
        RunError::Start(message) => format!("the {key} command can't start: {message}"),
        RunError::Killed => format!("the {key} command was ended by a signal: no result"),
        RunError::Input(message) => format!("the {key} command's input failed: {message}"),
    }
}

/// Whether the command uses the {workers} field: only then is a count granted from the ledger (Python's workerPlan).
fn uses_workers(argv: &[String]) -> Result<bool, String> {
    uses_field(argv, WORKERS)
}

/// Whether one item of the command uses the field `field` (a placeholder name, without the braces).
fn uses_field(argv: &[String], field: &str) -> Result<bool, String> {
    for item in argv {
        if placeholders::names(item)?.iter().any(|name| name == field) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// The worker count the run has and the reservation that holds it while the command runs (qg_common.workerGrant).
/// With {workers}: the ledger grants up to quality.coverage_workers_count (Python's suite_command.reservedWorkers, reserve):
/// it fails closed, any ledger or settings error is an error of the run, never a guessed count. Without {workers} the
/// command starts one process, which is held as one worker (Python's runCommand heldOrWarned): it fails open, a ledger
/// that can't be used is a warning on stderr and the run goes on without a reservation.
fn take_workers(home: &HomeConfig, machine: &Machine, uses_workers: bool) -> Result<(u32, Option<Reservation>), Stop> {
    let ledger = home.ledger_settings().map(|settings| Ledger::new(settings, machine.meminfo.clone()));
    if uses_workers {
        let ledger = ledger.map_err(grant_stop)?;
        let grant = Grant { wanted: u64::from(home.workers_count), cpus: machine.cpus, extra_kb: 0, wait_max: None };
        let reservation = ledger.reserve(&mut SystemClock::start(), &grant).map_err(grant_stop)?;
        if reservation.waited {
            eprintln!("suite_command: not even one worker fit next to the suites running now; started with 1 anyway");
        }
        let workers = u32::try_from(reservation.workers).map_err(|_| Stop::Error("the granted worker count is too large".to_string()))?;
        return Ok((workers, Some(reservation)));
    }
    match ledger.and_then(|ledger| ledger.hold(1)) {
        Ok(held) => Ok((1, Some(held))),
        Err(error) => {
            eprintln!("coverage-gate: the suite ledger can't be used ({error}); running without a reservation");
            Ok((1, None))
        }
    }
}

/// A grant that can't be made (qg_common.GrantFailed): the run is an error and nothing has started.
fn grant_stop(error: LedgerError) -> Stop {
    Stop::Error(format!("the worker count can't be worked out: {error}"))
}

/// The fields of the run: the repo (also the root), the report file and directory, and the worker count of the run.
fn run_fields(repo: &str, report: &Path, report_dir: &Path, workers: u32) -> BTreeMap<String, String> {
    BTreeMap::from([
        ("repo".to_string(), repo.to_string()),
        ("root".to_string(), repo.to_string()),
        ("report".to_string(), report.display().to_string()),
        (REPORT_DIR.to_string(), report_dir.display().to_string()),
        ("workers".to_string(), workers.to_string()),
    ])
}

/// The environment of the command (Python: sandboxArgv's env_pass and env_set, then commandEnv and its defaults). The
/// command gets an empty HOME and its own TMPDIR inside the run's directory; the sandbox also hides the real home and
/// binds the run's tmp directory as /tmp (run_sandboxed).
fn command_env(
    home: &HomeConfig,
    profile: &Profile,
    fields: &BTreeMap<String, String>,
    out: &Path,
    lang: &str,
) -> Result<Vec<(String, String)>, String> {
    // Python's commandEnv fills only the run's paths: {workers} and {changed_dirs} are not env fields.
    let env_fields: BTreeMap<String, String> = fields
        .iter()
        .filter(|(name, _)| matches!(name.as_str(), "repo" | "root" | "report" | REPORT_DIR))
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect();
    let mut own = Vec::new();
    for (name, value) in profile.env()? {
        own.push((name, placeholders::fill(&value, &env_fields)?));
    }
    set_default(&mut own, "PYTHONDONTWRITEBYTECODE", "1");
    set_default(&mut own, "COVERAGE_FILE", &out.join(format!(".coverage-{lang}")).display().to_string());
    let mut env = home.env_set.clone();
    env.push(("HOME".to_string(), out.join("home").display().to_string()));
    env.extend(own);
    env.push(("TMPDIR".to_string(), out.display().to_string()));
    Ok(env)
}

fn set_default(env: &mut Vec<(String, String)>, name: &str, value: &str) {
    if !env.iter().any(|(key, _)| key == name) {
        env.push((name.to_string(), value.to_string()));
    }
}

/// The file the coverage run wrote its report to, or None: the {report} file, or with coverage_file the path inside
/// {report_dir}, resolved, which must stay inside that directory and be a regular file (qg_common.reportPath).
fn report_path(profile: &Profile, report: &Path, report_dir: &Path) -> Result<Option<PathBuf>, String> {
    match profile.text("coverage_file")? {
        None => Ok(report.is_file().then(|| report.to_path_buf())),
        Some(name) => {
            let (Ok(resolved), Ok(base)) = (fs::canonicalize(report_dir.join(&name)), fs::canonicalize(report_dir)) else {
                return Ok(None);
            };
            Ok((resolved.starts_with(&base) && resolved.is_file()).then_some(resolved))
        }
    }
}

/// The coverage map of the report text (qg_common.measureCoverage's parsers).
fn parse(profile: &Profile, text: &str, repo: &str, cwd: &str) -> Result<Coverage, String> {
    let module_rel = profile.text("cwd")?.unwrap_or_default();
    if profile.text("coverage_format")?.as_deref() == Some("gocover") {
        let module = go_module(Path::new(cwd))?;
        parse_go_cover(text, &module, &module_rel).map_err(|e| e.to_string())
    } else {
        parse_lcov(text, repo, Some(cwd)).map_err(|e| e.to_string())
    }
}

/// The module path of the go.mod in `dir` (qg_common.goModule).
fn go_module(dir: &Path) -> Result<String, String> {
    let path = dir.join("go.mod");
    let text = fs::read_to_string(&path).map_err(|e| format!("{}: can't be read ({e})", path.display()))?;
    text.lines()
        .find(|line| line.starts_with("module "))
        .and_then(|line| line.split_whitespace().nth(1))
        .map(str::to_string)
        .ok_or_else(|| format!("no module line in {}", path.display()))
}

fn make_dir(path: &Path) -> Result<(), String> {
    fs::DirBuilder::new()
        .mode(0o700)
        .create(path)
        .map_err(|e| format!("{} can't be created ({e})", path.display()))
}

/// The run directory of one run: a fresh scratch directory with the report, home and tmp directories made. The report
/// file is `coverage-<lang>.out` inside it; the report directory is the command's {report_dir}.
struct RunDir {
    scratch: Scratch,
    report_file: PathBuf,
    report_dir: PathBuf,
}

impl RunDir {
    fn make(lang: &str) -> Result<RunDir, String> {
        let scratch = Scratch::create(lang)?;
        let out = scratch.dir.clone();
        let report_dir = out.join("report");
        let report_file = out.join(format!("coverage-{lang}.out"));
        make_dir(&report_dir)?;
        make_dir(&out.join("home"))?;
        make_dir(&out.join("tmp"))?;
        Ok(RunDir { scratch, report_file, report_dir })
    }

    fn out(&self) -> &Path {
        &self.scratch.dir
    }
}

static SCRATCH_COUNT: AtomicU64 = AtomicU64::new(0);

/// The fresh temporary directory of one run, removed when dropped (so every return path removes it).
struct Scratch {
    dir: PathBuf,
}

impl Scratch {
    fn create(lang: &str) -> Result<Scratch, String> {
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
        let count = SCRATCH_COUNT.fetch_add(1, Ordering::Relaxed);
        // nosemgrep: temp-dir — make_dir uses create_dir with mode 0700, so the unique path is exclusive and private.
        let dir = env::temp_dir().join(format!("coverage-gate-{lang}-{}-{nanos}-{count}", process::id()));
        make_dir(&dir)?;
        Ok(Scratch { dir })
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}
