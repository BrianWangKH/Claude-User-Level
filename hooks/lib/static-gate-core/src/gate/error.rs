//! Errors of the gate and the deadline helpers.

use super::*;

#[derive(Debug)]
pub(crate) enum Error {
    Message(String),
    Config(String),
    Deadline,
    RunCut,
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Message(s) => write!(f, "Error: {s}"),
            Self::Config(s) => f.write_str(s),
            Self::Deadline | Self::RunCut => f.write_str("DeadlineReached"),
        }
    }
}

pub(crate) type Result<T> = std::result::Result<T, Error>;

pub(crate) fn rule_error(error: RuleError) -> Error {
    match error {
        RuleError::Deadline => Error::Deadline,
        RuleError::InvalidConfig(s) => Error::Config(s),
        RuleError::Read(s) => Error::Message(s),
    }
}

pub(crate) fn tick(deadline: Option<Instant>) -> Result<()> {
    if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
        Err(Error::Deadline)
    } else {
        Ok(())
    }
}
