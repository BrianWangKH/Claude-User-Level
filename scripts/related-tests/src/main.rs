//! related-tests: the test files related to a branch's change, found by name with no map to maintain (a session tool: an
//! agent runs `~/.claude/scripts/bin/related-tests` in any repo). It prints the test files whose text names a changed
//! file, and exits; it never runs a test (the repo's own test command and its limits stay in charge).
//!
//! The changed files: the paths given (absolute, or relative to the working directory); with none, what the branch
//! changed against its diff base, working tree and untracked files included, deleted files too.
//! The test files: the files of the checkout under the "tests" entries of .claude/guard-paths.json as committed at the
//! diff base, whose file name matches one of home.json hooks related_tests_file_globs (a helper, a fixture or a snapshot
//! beside the tests is no test file). A changed test file is related itself.
//! A test file is related when its text names a changed file as a whole word (related-tests-core's naming rule: the
//! file name, or for a Python file the module name unless it is a generic stem; an unnamed suffix names no test).
//!
//! Output: stdout, the related test files, one per line, relative to the repo root, sorted. stderr: the base, a line per
//! changed file that a test names, the changed files no test names (the tool's limit, always shown). --relative-to <dir>
//! prints only the related test files under <dir>, relative to it; the ones outside are listed on stderr.
//! Exit 0 at least one related test file found (printed, or listed as outside with --relative-to); 1 none or nothing to
//! relate, with the reason on stderr and no path on stdout; 2 usage (a path outside the repo, a --relative-to that is no
//! directory of it).

mod change;
mod home;

use related_tests_core::{basename, names_of, path_matches, splitext, wildcard, Matcher, Naming};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::path::Path;
use std::process::ExitCode;

const NAME: &str = "related-tests";
const USAGE: &str = "usage: related-tests [--relative-to <dir>] [<path>...]";
const HELP: &str = "Print the test files whose text names a changed file (from anywhere inside the checkout).\n\
  --relative-to <dir>  print the related test files under <dir>, relative to it (where the repo's test command runs)\n\
  <path>               changed files to relate (default: the branch's change against its diff base)";

/// A run that stops: a usage error (exit 2) or a change that can't be read (exit 1).
enum Stop {
    Usage(String),
    Unusable(String),
}

impl From<String> for Stop {
    fn from(message: String) -> Stop {
        Stop::Unusable(message)
    }
}

/// The command line: `--relative-to <dir>` (or `--relative-to=<dir>`), the paths, and --help.
struct Parsed {
    relative_to: Option<String>,
    paths: Vec<String>,
    help: bool,
}

fn parse(args: &[String]) -> Result<Parsed, Stop> {
    let mut parsed = Parsed { relative_to: None, paths: Vec::new(), help: false };
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        if arg == "-h" || arg == "--help" {
            parsed.help = true;
        } else if arg == "--relative-to" {
            let value = rest.next().ok_or_else(|| Stop::Usage("argument --relative-to: expected one argument".to_string()))?;
            parsed.relative_to = Some(value.clone());
        } else if let Some(value) = arg.strip_prefix("--relative-to=") {
            parsed.relative_to = Some(value.to_string());
        } else if arg.starts_with('-') && arg != "-" {
            return Err(Stop::Usage(format!("unrecognized arguments: {arg}")));
        } else {
            parsed.paths.push(arg.clone());
        }
    }
    Ok(parsed)
}

fn main() -> ExitCode {
    // nosemgrep: args — this CLI parses requested paths; argv is not a trust or authorization decision.
    let args: Vec<String> = env::args().skip(1).collect();
    match run(&args) {
        Ok(code) => ExitCode::from(code),
        Err(Stop::Usage(message)) => {
            eprintln!("{USAGE}");
            eprintln!("{NAME}: error: {message}");
            ExitCode::from(2)
        }
        Err(Stop::Unusable(message)) => {
            eprintln!("{NAME}: {message}");
            ExitCode::from(1)
        }
    }
}

fn run(args: &[String]) -> Result<u8, Stop> {
    let parsed = parse(args)?;
    if parsed.help {
        println!("{USAGE}\n{HELP}");
        return Ok(0);
    }
    let directory = env::current_dir().map_err(|error| format!("no working directory: {error}"))?;
    let settings = home::settings(&home::root()?)?;
    let root = change::checkout_root(&directory)?;
    let base = change::diff_base(&root)?;
    let patterns = test_patterns(&root, &base)?;
    let changed = match &parsed.paths {
        paths if paths.is_empty() => change::changed_paths(&root, &base)?,
        paths => changed_given(&root, paths, &directory)?,
    };
    let command_dir = match &parsed.relative_to {
        Some(given) => command_directory(&root, given, &directory)?,
        None => None,
    };
    let tests = test_files(&root, &patterns, &settings)?;
    let namers = namers_of(&root, &changed, &tests, &settings.naming)?;
    if changed.is_empty() {
        eprintln!("{NAME}: no changed files against the diff base {}: nothing to relate", change::short(&base));
        return Ok(1);
    }
    let related: BTreeSet<String> = changed
        .iter()
        .flat_map(|path| namers[path].iter().cloned())
        .chain(changed.iter().filter(|path| tests.contains(*path)).cloned())
        .collect();
    eprintln!("{NAME}: base {}, {} changed file(s), {} related test file(s)", change::short(&base), changed.len(), related.len());
    for line in explanation(&changed, &namers, &tests, &settings.naming) {
        eprintln!("{line}");
    }
    if related.is_empty() {
        eprintln!("{NAME}: no test names the changed files: give the test paths yourself, or run the full test command");
        return Ok(1);
    }
    let related: Vec<String> = related.into_iter().collect();
    let Some(dir) = command_dir else {
        println!("{}", related.join("\n"));
        return Ok(0);
    };
    let prefix = format!("{dir}/");
    let (inside, outside): (Vec<&String>, Vec<&String>) = related.iter().partition(|path| path.starts_with(&prefix));
    eprintln!("outside {dir}: run with their own command: {}", outside.len());
    for path in &outside {
        eprintln!("  {path}");
    }
    if !inside.is_empty() {
        let relative: Vec<&str> = inside.iter().map(|path| &path.as_str()[prefix.len()..]).collect();
        println!("{}", relative.join("\n"));
    }
    Ok(0)
}

/// The test paths of the repo at the diff base; Unusable when it names none.
fn test_patterns(root: &Path, base: &str) -> Result<Vec<String>, Stop> {
    match change::test_patterns(root, base)? {
        None => Err(Stop::Unusable(format!(
            "no {} at the diff base {}: the repo names no test paths, so the related tests can't be found (run the repo's full test command)",
            change::GUARD_PATHS_FILE,
            change::short(base)
        ))),
        Some(patterns) if patterns.is_empty() => Err(Stop::Unusable(format!(
            "{} at the diff base {} names no tests: the related tests can't be found (run the repo's full test command)",
            change::GUARD_PATHS_FILE,
            change::short(base)
        ))),
        Some(patterns) => Ok(patterns),
    }
}

/// The paths given on the command line as repo-relative paths, sorted; a path outside the repo is a usage error.
fn changed_given(root: &Path, given: &[String], directory: &Path) -> Result<Vec<String>, Stop> {
    let paths = given
        .iter()
        .map(|path| change::repo_path(root, path, directory).map_err(Stop::Usage))
        .collect::<Result<BTreeSet<String>, Stop>>()?;
    Ok(paths.into_iter().collect())
}

/// --relative-to as a repo-relative directory; None for the repo root itself. A directory that is not in the repo is a
/// usage error.
fn command_directory(root: &Path, given: &str, directory: &Path) -> Result<Option<String>, Stop> {
    let relative = change::repo_path(root, given, directory).map_err(Stop::Usage)?;
    if !root.join(&relative).is_dir() {
        return Err(Stop::Usage(format!("--relative-to {given}: no such directory in the repo {}", root.display())));
    }
    Ok((relative != ".").then_some(relative))
}

/// Whether a repo-relative path is a test file: under the test paths and named like a test file.
fn is_test_file(path: &str, patterns: &[String], globs: &[String]) -> bool {
    patterns.iter().any(|pattern| path_matches(path, pattern)) && globs.iter().any(|glob| wildcard(glob, basename(path)))
}

/// The test files of the working tree (tracked or untracked, still on disk), repo-relative and sorted.
fn test_files(root: &Path, patterns: &[String], settings: &home::Settings) -> Result<BTreeSet<String>, Stop> {
    let mut tests = BTreeSet::new();
    for path in change::listed_files(root)? {
        if !path.is_empty() && is_test_file(&path, patterns, &settings.file_globs) && root.join(&path).is_file() {
            tests.insert(path);
        }
    }
    Ok(tests)
}

/// {changed path: the other test files whose text names it}, each list in the order of the tests (a test naming itself
/// is no relation).
fn namers_of(
    root: &Path,
    changed: &[String],
    tests: &BTreeSet<String>,
    naming: &Naming,
) -> Result<BTreeMap<String, Vec<String>>, Stop> {
    let mut texts = Vec::with_capacity(tests.len());
    for test in tests {
        let bytes = fs::read(root.join(test)).map_err(|error| format!("{test}: {error}"))?;
        texts.push((test, String::from_utf8_lossy(&bytes).into_owned()));
    }
    let mut namers = BTreeMap::new();
    for path in changed {
        let matcher = Matcher::new(&names_of(path, naming))?;
        let named: Vec<String> = texts
            .iter()
            .filter(|(test, text)| *test != path && matcher.as_ref().is_some_and(|matcher| matcher.is_match(text)))
            .map(|(test, _)| test.to_string())
            .collect();
        namers.insert(path.clone(), named);
    }
    Ok(namers)
}

/// The stderr lines that say who names each changed file, then the changed files no test names (the tool's limit).
fn explanation(changed: &[String], namers: &BTreeMap<String, Vec<String>>, tests: &BTreeSet<String>, naming: &Naming) -> Vec<String> {
    let mut lines = Vec::new();
    let mut unnamed = Vec::new();
    for path in changed {
        let mut parts = Vec::new();
        if tests.contains(path) {
            parts.push("a changed test file".to_string());
        }
        if !namers[path].is_empty() {
            parts.push(format!("named by {}", namers[path].join(", ")));
        }
        if parts.is_empty() {
            unnamed.push(unnamed_note(path, naming));
        } else {
            lines.push(format!("{path}: {}", parts.join("; ")));
        }
    }
    lines.push(format!("no test names (only the full run covers these): {}", unnamed.len()));
    lines.extend(unnamed);
    lines
}

/// The line of a changed path no test names: the path, and the reason when it has no file name or its suffix names no
/// test.
fn unnamed_note(path: &str, naming: &Naming) -> String {
    let name = basename(path);
    if name.trim().is_empty() {
        return format!("  {path} (a directory git lists whole, such as a nested repository: no file name to look for)");
    }
    let suffix = splitext(name).1;
    if !suffix.is_empty() && naming.unnamed_suffixes.iter().any(|unnamed| unnamed == suffix) {
        format!("  {path} ({suffix} names no test)")
    } else {
        format!("  {path}")
    }
}
