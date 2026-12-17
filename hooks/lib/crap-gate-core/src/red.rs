//! The red-check classification of a first tests commit: whether a test run's exit code, output
//! tail and the language's config make it the expected red, and if not, the finding's text.

use crate::text::{py_isspace, splitlines};

/// What a command did, as the caller's runner reports it. Mirrors qg_common's Exited, TimedOut and NoResult.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// The command ended by itself with this exit code.
    Exited(i64),
    /// The command's own timeout ran out.
    TimedOut,
    /// A run that can't count as an observation, with the reason.
    NoResult(String),
}

/// qg_common's verdicts of an outcome.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Passed,
    Failed,
    TimedOut,
    NoResult,
}

impl Outcome {
    /// Exit 0 passes; a code in `failed_codes` is a failure; anything else is no result. Only positive evidence passes.
    pub fn verdict(&self, failed_codes: &[i64]) -> Verdict {
        match self {
            Outcome::Exited(0) => Verdict::Passed,
            Outcome::Exited(code) if failed_codes.contains(code) => Verdict::Failed,
            Outcome::Exited(_) => Verdict::NoResult,
            Outcome::TimedOut => Verdict::TimedOut,
            Outcome::NoResult(_) => Verdict::NoResult,
        }
    }

    fn exited_with(&self, codes: &[i64]) -> bool {
        matches!(self, Outcome::Exited(code) if codes.contains(code))
    }

    /// The outcome as a message names it (qg_common describe).
    pub fn describe(&self) -> String {
        match self {
            Outcome::Exited(code) => format!("exit {code}"),
            Outcome::TimedOut => "timed out".to_string(),
            Outcome::NoResult(reason) => format!("no usable result: {reason}"),
        }
    }
}

/// The caller's result of starting the language's test command.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RedRun<'a> {
    /// The command never started; the text is the reason (qg_common.NotStarted).
    NotStarted(&'a str),
    /// The command ran: its outcome and the output tail.
    Ran { outcome: &'a Outcome, tail: &'a str },
}

/// The language's red-check keys. `expected_exit_codes` is None when the key is absent from the language's config
/// (the message then says so); the other two are read as empty when absent.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RedConfig {
    pub expected_exit_codes: Option<Vec<i64>>,
    pub invalid_exit_codes: Vec<i64>,
    pub invalid_patterns: Vec<String>,
}

/// describeRun: the outcome's text, and when the config lacks the key (and the run was not a timeout) the note that
/// says only exit 0 counts as a result.
fn describe_run(outcome: &Outcome, key_present: bool, key: &str) -> String {
    let text = outcome.describe();
    if key_present || outcome.verdict(&[]) == Verdict::TimedOut {
        text
    } else {
        format!("{text}; {key} is not set for this language, so only exit 0 counts as a result")
    }
}

/// The last three lines of the stripped tail, joined with " | " and cut to 300 characters.
fn last_lines(tail: &str) -> String {
    let stripped = tail.trim_matches(py_isspace);
    let lines = splitlines(stripped);
    lines[lines.len().saturating_sub(3)..]
        .join(" | ")
        .chars()
        .take(300)
        .collect()
}

/// The finding for one language's first tests run, or None when the run is the expected red. `test_hint` is the
/// caller's commandHint for the test key (named in the messages that point at the command).
pub fn red_finding(
    lang: &str,
    run: &RedRun,
    config: &RedConfig,
    test_hint: &str,
) -> Option<String> {
    let (outcome, tail) = match run {
        RedRun::NotStarted(error) => {
            return Some(format!(
                "{lang}: the test command didn't start ({error}); {test_hint}"
            ));
        }
        RedRun::Ran { outcome, tail } => (*outcome, *tail),
    };
    let expected = config.expected_exit_codes.as_deref().unwrap_or(&[]);
    let last = last_lines(tail);
    let wrong: Vec<&str> = config
        .invalid_patterns
        .iter()
        .filter(|pattern| tail.contains(pattern.as_str()))
        .map(String::as_str)
        .collect();
    match outcome.verdict(expected) {
        Verdict::Passed => Some(format!(
            "{lang}: the suite passes with the new tests and no implementation ({}): \
             they don't test the missing behaviour",
            outcome.describe()
        )),
        Verdict::TimedOut => Some(format!("{lang}: the test run timed out")),
        _ if outcome.exited_with(&config.invalid_exit_codes) => Some(format!(
            "{lang}: the tests didn't run ({}, red_invalid_exit_codes): {last}; {test_hint}",
            outcome.describe()
        )),
        _ if !wrong.is_empty() => Some(format!(
            "{lang}: the tests fail for the wrong reason ({}): {last}",
            wrong.join(", ")
        )),
        Verdict::NoResult => Some(format!(
            "{lang}: no test result: the tests ended with {}, which is not an expected red \
             (red_expected_exit_codes): {last}",
            describe_run(
                outcome,
                config.expected_exit_codes.is_some(),
                "red_expected_exit_codes"
            )
        )),
        Verdict::Failed => None,
    }
}
