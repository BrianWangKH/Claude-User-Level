//! The run job. The mutants a previous run already judged on the same file
//! content keep that result (reuse.rs) and are not run again; a previous survivor is never kept, it runs again. The rest
//! run on the granted worker slots: each slot has its
//! own scratch copy of the checkout, and a mutant is written into the copy's file, the tests run there (through the
//! executor: the gate sandbox in production, an injected one in tests), and the copy's file is restored before the next
//! mutant. A language with `select` reads coverage contexts or runs a baseline (baseline.rs), and each mutant runs the tests that
//! executed its line, else its related test files, else the whole command (contexts.rs). The checkout itself is never
//! written. The first mutant with no usable result stops the scan (an error, never a pass); the other slots finish the
//! run they are in and take no more.

use crate::apply::apply;
use crate::baseline::{self, Execute, Found};
use crate::command::{self, TestCommand};
use crate::config::RunLimits;
use crate::contexts::{self, Chosen, Contexts};
use crate::copy::copy_checkout;
use crate::input::checked_relative;
use crate::invoke::{fill, Slot};
use crate::mutant::Mutant;
use crate::outcome::{classify, Outcome};
use crate::reuse::{self, Previous, TestFile};
use crate::slots;
use crate::timeout::mutant_timeout;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::env;
use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub use coverage_gate_core::{HomeConfig, Machine};
pub use gate_runner_core::ledger::{Clock, SystemClock};
pub use gate_runner_core::runner::{Invocation, Output, ProcessRunner, RunError};
pub use gate_runner_core::sandbox::{run_sandboxed, Policy};

/// pytest's exit code when nothing was collected: the run didn't test, so the whole command decides.
const NO_TESTS: i32 = 5;

/// Why the run stops without judging: the language has nothing to run (skipped, exit 3), or the run can't be made
/// (an error, exit 2).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Stop {
    Skipped(String),
    Error(String),
}

/// What the coverage run measured: its wall-clock seconds and the worker count it ran with.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Baseline {
    pub seconds: f64,
    pub workers: u64,
}

/// Everything a run reads from the home and the machine. `execute` runs one command under a policy: production passes
/// the gate sandbox (`sandboxed`), a test passes a fake.
pub struct Setup<'a> {
    pub home: &'a HomeConfig,
    pub limits: &'a RunLimits,
    pub machine: &'a Machine,
    pub execute: &'a Execute<'a>,
}

/// The inputs of `run_with` beyond the plan: the previous run's results (reuse) and the contexts helper of a `select`
/// (qg_cov_contexts.py).
pub struct Extras<'a> {
    pub contexts: Option<&'a Path>,
    pub previous: &'a [Previous],
    pub helper: Option<&'a Path>,
}

impl Extras<'static> {
    /// No previous results and no helper: a run without reuse, for a language with no `select`.
    pub fn none() -> Extras<'static> {
        Extras { contexts: None, previous: &[], helper: None }
    }
}

/// The production executor: the command runs in the gate sandbox, with the real process runner.
pub fn sandboxed(home: &HomeConfig) -> impl Fn(&Invocation, &Policy) -> Result<Output, RunError> + Sync + '_ {
    move |invocation, policy| run_sandboxed(&ProcessRunner, invocation, None, &home.sandbox, policy)
}

/// One mutant's result: its place in the plan (`id`, the index in the plan's list), the mutant and its outcome.
/// `sha256` is the mutated file's content hash when the scan read it (the key of a later reuse). `reused` marks a result
/// kept from a previous run; `tests` says which tests judged it ("whole", "selected" or "related"; None when reused).
/// `test_files` are the test files that ran for it with their hashes (the catchers a caught result is reused by); empty
/// when the run could not list them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Judged {
    pub id: usize,
    pub mutant: Mutant,
    pub outcome: Outcome,
    pub sha256: String,
    pub reused: bool,
    pub tests: Option<&'static str>,
    pub test_files: Vec<TestFile>,
}

/// The results of a run and the notes of its selections that fell back to the whole command.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Run {
    pub judged: Vec<Judged>,
    pub fallbacks: Vec<String>,
}

/// What the run has to judge: a mutant, its place in the plan and its file's hash.
struct Todo {
    id: usize,
    mutant: Mutant,
    sha256: String,
}

/// Runs the selected mutants of `language` on the checkout `repo`, with the timing of the coverage run `baseline`.
/// The language's test command is looked up first, so a skipped language is skipped even with no mutant.
pub fn run<C: Clock>(
    setup: &Setup,
    repo: &Path,
    language: &str,
    mutants: &[Mutant],
    baseline: Baseline,
    clock: &mut C,
) -> Result<Vec<Judged>, Stop> {
    run_with(setup, repo, language, mutants, baseline, clock, &Extras::none()).map(|run| run.judged)
}

/// `run` with the reuse of previous results and the selection helper (`extras`).
pub fn run_with<C: Clock>(
    setup: &Setup,
    repo: &Path,
    language: &str,
    mutants: &[Mutant],
    baseline: Baseline,
    clock: &mut C,
    extras: &Extras,
) -> Result<Run, Stop> {
    let command = command::load(setup.home, repo, language)?;
    if mutants.is_empty() {
        return Ok(Run::default());
    }
    let hashes = file_hashes(repo, mutants).map_err(Stop::Error)?;
    let current = current_test_hashes(repo, extras.previous);
    let mut judged = Vec::new();
    let mut todo = Vec::new();
    for (id, mutant) in mutants.iter().enumerate() {
        let sha256 = hashes.get(&mutant.file).cloned().unwrap_or_default();
        match reuse::reuse(extras.previous, mutant, &sha256, &current) {
            Some(kept) => judged.push(Judged {
                id,
                mutant: mutant.clone(),
                outcome: kept.outcome,
                sha256,
                reused: true,
                tests: None,
                test_files: kept.test_files,
            }),
            None => todo.push(Todo { id, mutant: mutant.clone(), sha256 }),
        }
    }
    let mut fallbacks = Vec::new();
    if !todo.is_empty() {
        let timeout = mutant_timeout(baseline.seconds, setup.limits, baseline.workers, 1).map_err(Stop::Error)?;
        let count = todo.len() as u64;
        let wanted = setup.limits.parallel_max.min(count);
        let reservation =
            slots::take(setup.home, &setup.machine.meminfo, setup.machine.cpus, wanted, clock).map_err(Stop::Error)?;
        let scratch = Scratch::create().map_err(Stop::Error)?;
        let contexts = contexts_for(setup, &command, repo, extras, &todo, &scratch.dir, reservation.workers, language, &mut fallbacks)?;
        let slot_count = reservation.workers.min(count) as usize;
        let job = Job {
            setup,
            command: &command,
            repo,
            timeout,
            todo: &todo,
            scratch: &scratch.dir,
            contexts: contexts.as_ref(),
            next: AtomicUsize::new(0),
            failed: AtomicBool::new(false),
        };
        let judged_now = job.run_slots(slot_count).map_err(Stop::Error);
        drop(reservation);
        judged.extend(judged_now?);
    }
    judged.sort_by_key(|item| item.id);
    Ok(Run { judged, fallbacks })
}

/// The contexts of a `select` language's baseline, or None when the language has no `select` or its selection can't be
/// used (then the note says why, and every mutant runs the whole command).
#[allow(clippy::too_many_arguments)]
fn contexts_for(
    setup: &Setup,
    command: &TestCommand,
    repo: &Path,
    extras: &Extras,
    todo: &[Todo],
    scratch: &Path,
    workers: u64,
    language: &str,
    fallbacks: &mut Vec<String>,
) -> Result<Option<Contexts>, Stop> {
    let Some(spec) = &command.select else {
        return Ok(None);
    };
    let helper = extras
        .helper
        .ok_or_else(|| Stop::Error("the test selection needs the contexts helper (hooks/lib/qg_cov_contexts.py)".to_string()))?;
    let mut files: BTreeMap<String, BTreeSet<usize>> = BTreeMap::new();
    for item in todo {
        files.entry(item.mutant.file.clone()).or_default().insert(item.mutant.line);
    }
    if let Some(saved) = extras.contexts {
        let dir = scratch.join("saved");
        let copy = prepare(&dir, repo).map_err(Stop::Error)?;
        let slot = Slot { home: setup.home, command, dir: &dir, copy: &copy, timeout: None };
        if let Ok(Found::Contexts(contexts)) = baseline::saved(&slot, spec, helper, &files, workers, setup.execute, saved) {
            eprintln!("mutation-scan: using coverage contexts without a baseline");
            return Ok(Some(contexts));
        }
    }
    let dir = scratch.join("baseline");
    let copy = prepare(&dir, repo).map_err(Stop::Error)?;
    let slot = Slot { home: setup.home, command, dir: &dir, copy: &copy, timeout: None };
    match baseline::baseline(&slot, spec, helper, &files, workers, setup.execute).map_err(Stop::Error)? {
        Found::Contexts(contexts) => Ok(Some(contexts)),
        Found::NotUsed(why) => {
            fallbacks.push(format!("{language}: test selection not used, {why}; every mutant ran the whole test command"));
            Ok(None)
        }
    }
}

/// The sha256 (lowercase hex) of each mutated file's content in the checkout.
fn file_hashes(repo: &Path, mutants: &[Mutant]) -> Result<BTreeMap<String, String>, String> {
    let mut out = BTreeMap::new();
    for mutant in mutants {
        if out.contains_key(&mutant.file) {
            continue;
        }
        let path = repo.join(checked_relative(&mutant.file)?);
        let bytes = fs::read(&path).map_err(|e| format!("{}: can't be read ({e})", path.display()))?;
        out.insert(mutant.file.clone(), sha256_hex(&bytes));
    }
    Ok(out)
}

/// The sha256 (lowercase hex) of some bytes.
fn sha256_hex(bytes: &[u8]) -> String {
    Sha256::digest(bytes).iter().map(|byte| format!("{byte:02x}")).collect()
}

/// The sha256 of a repo-relative file now; None when it is not a path inside the repo or can't be read (it is gone).
fn hash_of(repo: &Path, file: &str) -> Option<String> {
    let path = repo.join(checked_relative(file).ok()?);
    fs::read(path).ok().map(|bytes| sha256_hex(&bytes))
}

/// The current sha256 of every test file a previous result recorded: what a caught result's catchers are checked against.
fn current_test_hashes(repo: &Path, previous: &[Previous]) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for test in previous.iter().flat_map(|item| item.test_files.iter()) {
        if !out.contains_key(&test.file) {
            if let Some(hash) = hash_of(repo, &test.file) {
                out.insert(test.file.clone(), hash);
            }
        }
    }
    out
}

/// A directory with its home and tmp, and a copy of the checkout in it (the baseline's, or a slot's).
fn prepare(dir: &Path, repo: &Path) -> Result<PathBuf, String> {
    for sub in ["home", "tmp"] {
        fs::create_dir_all(dir.join(sub)).map_err(|e| format!("{} can't be created ({e})", dir.join(sub).display()))?;
    }
    let copy = dir.join("copy");
    copy_checkout(repo, &copy)?;
    Ok(copy)
}

/// The shared state of one run: the mutants not yet taken, and whether a slot has failed.
struct Job<'a> {
    setup: &'a Setup<'a>,
    command: &'a TestCommand,
    repo: &'a Path,
    timeout: Duration,
    todo: &'a [Todo],
    scratch: &'a Path,
    contexts: Option<&'a Contexts>,
    next: AtomicUsize,
    failed: AtomicBool,
}

impl Job<'_> {
    /// Runs the slots on their own threads and collects their results in plan order.
    fn run_slots(&self, slot_count: usize) -> Result<Vec<Judged>, String> {
        let parts: Vec<Result<Vec<Judged>, String>> = thread::scope(|scope| {
            let handles: Vec<_> = (0..slot_count).map(|slot| scope.spawn(move || self.slot(slot))).collect();
            handles
                .into_iter()
                .map(|handle| handle.join().unwrap_or_else(|_| Err("a mutant slot ended abnormally".to_string())))
                .collect()
        });
        let mut judged = Vec::new();
        for part in parts {
            judged.extend(part?);
        }
        judged.sort_by_key(|item| item.id);
        Ok(judged)
    }

    /// One slot; a failure of any kind stops every slot from taking more mutants.
    fn slot(&self, slot: usize) -> Result<Vec<Judged>, String> {
        let result = self.slot_work(slot);
        if result.is_err() {
            self.failed.store(true, Ordering::SeqCst);
        }
        result
    }

    /// The slot's own copy of the checkout, then the mutants in plan order until none is left or a slot failed.
    fn slot_work(&self, slot: usize) -> Result<Vec<Judged>, String> {
        let dir = self.scratch.join(format!("slot-{slot}"));
        let copy = prepare(&dir, self.repo)?;
        let tree = contexts::tree_files(&copy);
        let view = Slot { home: self.setup.home, command: self.command, dir: &dir, copy: &copy, timeout: Some(self.timeout) };
        let mut unmutated = HashMap::new();
        let mut hashes = HashMap::new();
        let mut judged = Vec::new();
        while !self.failed.load(Ordering::SeqCst) {
            let index = self.next.fetch_add(1, Ordering::SeqCst);
            let Some(item) = self.todo.get(index) else { break };
            let mutant = &item.mutant;
            let (outcome, used) = self.judge(&view, &tree, mutant, &mut unmutated).map_err(|problem| {
                format!("mutant {} ({}:{}, {}): {problem}", item.id, mutant.file, mutant.line, mutant.op)
            })?;
            let test_files = self.test_files_of(&used, &tree, &mut hashes);
            judged.push(Judged {
                id: item.id,
                mutant: mutant.clone(),
                outcome,
                sha256: item.sha256.clone(),
                reused: false,
                tests: Some(used.name()),
                test_files,
            });
        }
        Ok(judged)
    }

    /// The outcome of one mutant and the tests that judged it. With `select`: the tests that executed its line, else its
    /// related test files; a survivor of a partly covered line whose selection was narrower is retried with the related
    /// files (runSelected).
    fn judge(
        &self,
        slot: &Slot,
        tree: &[String],
        mutant: &Mutant,
        unmutated: &mut HashMap<Vec<String>, bool>,
    ) -> Result<(Outcome, Chosen), String> {
        let (Some(contexts), Some(spec)) = (self.contexts, self.command.select.as_ref()) else {
            let (outcome, _) = self.judged(slot, mutant, &Chosen::Whole, unmutated)?;
            return Ok((outcome, Chosen::Whole));
        };
        let touch = contexts.touched(&mutant.file, mutant.line);
        let read = |path: &str| contexts::read_text(slot.copy, path);
        let first = contexts::choose(&touch, &mutant.file, &spec.related, tree, &read);
        let (outcome, used) = self.judged(slot, mutant, &first, unmutated)?;
        let narrowed = matches!(first, Chosen::Selected(_)) && touch.partial && used != Chosen::Whole;
        if outcome == Outcome::Survived && narrowed {
            let retry = contexts::related_choice(&mutant.file, &spec.related, tree, &read);
            if self.argv_of(slot, &retry)? != self.argv_of(slot, &first)? {
                let (retried, retry_used) = self.judged(slot, mutant, &retry, unmutated)?;
                return Ok((retried, retry_used));
            }
        }
        Ok((outcome, used))
    }

    /// The test files a choice runs, with their sha256 (sorted by path): the files of the selected test ids, the related
    /// files, or for the whole command the tree's files that match the language's test file names. Empty when any of them
    /// can't be hashed or the whole command's files can't be named (a language with no select): then nothing it caught
    /// is reused.
    fn test_files_of(&self, chosen: &Chosen, tree: &[String], hashes: &mut HashMap<String, Option<String>>) -> Vec<TestFile> {
        let files: BTreeSet<String> = match chosen {
            Chosen::Selected(nodes) => nodes.iter().map(|node| node.split("::").next().unwrap_or_default().to_string()).collect(),
            Chosen::Related(files) => files.iter().cloned().collect(),
            Chosen::Whole => match self.command.select.as_ref() {
                Some(spec) => tree
                    .iter()
                    .filter(|path| {
                        let name = path.rsplit('/').next().unwrap_or(path);
                        spec.related.files.iter().any(|pattern| contexts::wildcard(pattern, name))
                    })
                    .cloned()
                    .collect(),
                None => BTreeSet::new(),
            },
        };
        let mut out = Vec::new();
        for file in files {
            let hash = hashes.entry(file.clone()).or_insert_with(|| hash_of(self.repo, &file)).clone();
            match hash {
                Some(sha256) => out.push(TestFile { file, sha256 }),
                None => return Vec::new(),
            }
        }
        out
    }

    /// Runs the mutant on `chosen` and returns its outcome and the tests that produced it. A run with selected tests
    /// that collected nothing, or a catch that the same selection doesn't pass unmutated, is rerun with the whole command
    /// (runSelected): a catch counts only when the selected tests pass on the unmutated code.
    fn judged(
        &self,
        slot: &Slot,
        mutant: &Mutant,
        chosen: &Chosen,
        unmutated: &mut HashMap<Vec<String>, bool>,
    ) -> Result<(Outcome, Chosen), String> {
        let argv = self.argv_of(slot, chosen)?;
        let result = self.execute_mutant(slot, mutant, &argv)?;
        let selected = *chosen != Chosen::Whole;
        if selected && matches!(&result, Ok(output) if output.exit_code == NO_TESTS) {
            return self.judged(slot, mutant, &Chosen::Whole, unmutated);
        }
        let outcome = classify(result.as_ref(), &self.command.rules)?;
        if selected && outcome == Outcome::Caught && !self.passes_unmutated(slot, &argv, unmutated) {
            return self.judged(slot, mutant, &Chosen::Whole, unmutated);
        }
        Ok((outcome, chosen.clone()))
    }

    /// Whether the argv passes on the slot's copy as it is now (unmutated), cached per argv for the slot.
    fn passes_unmutated(&self, slot: &Slot, argv: &[String], unmutated: &mut HashMap<Vec<String>, bool>) -> bool {
        if let Some(known) = unmutated.get(argv) {
            return *known;
        }
        let passed = match slot.invocation(argv, Vec::new(), 1) {
            Ok((invocation, policy)) => matches!((self.setup.execute)(&invocation, &policy), Ok(output) if output.exit_code == 0),
            Err(_) => false,
        };
        unmutated.insert(argv.to_vec(), passed);
        passed
    }

    /// Writes the mutant into the copy, runs `argv` on it, restores the copy's file and returns the run's result.
    fn execute_mutant(&self, slot: &Slot, mutant: &Mutant, argv: &[String]) -> Result<Result<Output, RunError>, String> {
        let (invocation, policy) = slot.invocation(argv, Vec::new(), 1)?;
        let file = slot.copy.join(checked_relative(&mutant.file)?);
        let original = fs::read_to_string(&file).map_err(|e| format!("{}: can't be read ({e})", file.display()))?;
        let mutated = apply(&original, mutant)?;
        fs::write(&file, &mutated).map_err(|e| format!("{}: can't be written ({e})", file.display()))?;
        let result = (self.setup.execute)(&invocation, &policy);
        fs::write(&file, &original).map_err(|e| format!("{}: can't be restored ({e})", file.display()))?;
        Ok(result)
    }

    /// The concrete argv of a choice: the whole test command, or the selection's pytest command with --rootdir, -x and the
    /// test ids or files appended literally (a node id with braces is never a placeholder). Related files are given
    /// relative to the command's cwd, as pytest reads them.
    fn argv_of(&self, slot: &Slot, chosen: &Chosen) -> Result<Vec<String>, String> {
        match chosen {
            Chosen::Whole => fill(&self.command.argv, slot.copy, 1),
            Chosen::Selected(items) | Chosen::Related(items) => {
                let spec = self.command.select.as_ref().ok_or("a test selection needs the language's select")?;
                let mut argv = fill(&spec.pytest, slot.copy, 1)?;
                argv.push(format!("--rootdir={}", slot.command_dir()));
                argv.push("-x".to_string());
                let cwd = &self.command.cwd;
                match chosen {
                    Chosen::Related(_) => argv.extend(items.iter().map(|path| from_cwd(path, cwd))),
                    _ => argv.extend(items.iter().cloned()),
                }
                Ok(argv)
            }
        }
    }
}

/// A repo-relative file path as seen from the directory `cwd` (os.path.relpath of the file's directory, then its name).
fn from_cwd(path: &str, cwd: &str) -> String {
    let (dir, name) = path.rsplit_once('/').unwrap_or(("", path));
    match baseline::relative_dir(dir, cwd).as_str() {
        "." => name.to_string(),
        rel => format!("{rel}/{name}"),
    }
}

/// The directory a run's slots work in, removed when the run ends (also on an error).
struct Scratch {
    dir: PathBuf,
}

static SCRATCH_COUNT: AtomicU64 = AtomicU64::new(0);

impl Scratch {
    fn create() -> Result<Scratch, String> {
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_nanos()).unwrap_or(0);
        let count = SCRATCH_COUNT.fetch_add(1, Ordering::Relaxed);
        // nosemgrep: temp-dir — create the unique scratch directory atomically with owner-only permissions.
        let dir = env::temp_dir().join(format!("mutation-run-{}-{nanos}-{count}", process::id()));
        fs::DirBuilder::new()
            .mode(0o700)
            .create(&dir)
            .map_err(|e| format!("{} can't be created ({e})", dir.display()))?;
        Ok(Scratch { dir })
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}
