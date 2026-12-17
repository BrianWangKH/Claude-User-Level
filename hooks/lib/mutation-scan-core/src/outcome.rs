//! The outcome of one mutant run. Positive evidence only: caught needs a code the language lists in
//! failed_exit_codes; invalid needs a code in invalid_exit_codes, or a failed run whose output holds an invalid pattern;
//! a run that timed out is a timeout; exit 0 is survived. Any other result (a signal, a code the profile does not list,
//! a program that could not start for another reason) has no usable result, and it is an error: the scan never passes on it.

use gate_runner_core::runner::{Output, RunError};

/// The text run_sandboxed gives an error when the program itself did not start (gate-runner-core's sandbox.rs).
pub const NOT_STARTED: &str = "didn't start";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Caught,
    Survived,
    Invalid,
    Timeout,
}

impl Outcome {
    pub fn name(self) -> &'static str {
        match self {
            Outcome::Caught => "caught",
            Outcome::Survived => "survived",
            Outcome::Invalid => "invalid",
            Outcome::Timeout => "timeout",
        }
    }
}

/// The exit-code and output rules of the language's test command (its profile keys failed_exit_codes,
/// invalid_exit_codes and invalid_patterns).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Rules {
    pub failed_codes: Vec<i32>,
    pub invalid_codes: Vec<i32>,
    pub invalid_patterns: Vec<String>,
}

/// The outcome of a run, or the problem when the run has no usable result.
pub fn classify(result: Result<&Output, &RunError>, rules: &Rules) -> Result<Outcome, String> {
    let output = match result {
        Ok(output) => output,
        Err(RunError::Timeout) => return Ok(Outcome::Timeout),
        Err(RunError::Start(message)) if message.contains(NOT_STARTED) => return Ok(Outcome::Invalid),
        Err(error) => return Err(format!("the test command has no usable result ({error:?})")),
    };
    let code = output.exit_code;
    if code == 0 {
        return Ok(Outcome::Survived);
    }
    let failed = rules.failed_codes.contains(&code);
    let tail = format!("{}{}", output.stdout, output.stderr);
    if rules.invalid_codes.contains(&code) || (failed && rules.invalid_patterns.iter().any(|p| tail.contains(p.as_str()))) {
        return Ok(Outcome::Invalid);
    }
    if failed {
        return Ok(Outcome::Caught);
    }
    Err(format!("the test command exited {code}, which failed_exit_codes does not list: no test result"))
}
