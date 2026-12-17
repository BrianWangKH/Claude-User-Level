//! The ledger's error. A grant never guesses a count: every variant ends the call with nothing held.

use std::fmt;
use std::io;

#[derive(Debug)]
pub enum LedgerError {
    /// A setting missing or out of range, named by its key (`settings::from_hooks`).
    Settings(String),
    /// The host's numbers can't be used: /proc/meminfo (or the meminfo file) or the CPU list.
    Host(String),
    /// A count the call can't take (`reserve_all` below 1, memory workers below the count).
    Usage(String),
    /// `extra_kb` is held and no worker fits after the wait.
    NoRoom(String),
    /// A ledger directory or reservation file operation failed.
    Io(io::Error),
}

impl fmt::Display for LedgerError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LedgerError::Settings(text) | LedgerError::Host(text) | LedgerError::Usage(text) | LedgerError::NoRoom(text) => {
                f.write_str(text)
            }
            LedgerError::Io(error) => write!(f, "{error}"),
        }
    }
}

impl std::error::Error for LedgerError {}

impl From<io::Error> for LedgerError {
    fn from(error: io::Error) -> Self {
        LedgerError::Io(error)
    }
}
