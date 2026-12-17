//! The machine-wide ledger of the test workers running at the same time (`hooks/lib/suite_ledger.py`): memory and CPUs
//! are granted from one file per reservation, each held under an flock for the life of its run, so suites running
//! together never take more workers than the machine has. Split by job: maths (pure grant arithmetic), parse (the
//! host's text inputs), settings (checked config values), clock (time and sleep, injected), files (the lock and the
//! reservation files), calls (peek, reserve, `reserve_all`, hold), error.

pub mod calls;
pub mod claim;
pub mod clock;
pub mod error;
pub mod files;
pub mod maths;
pub mod parse;
pub mod settings;

pub use calls::{Fixed, Grant, Ledger};
pub use clock::{Clock, SystemClock};
pub use error::LedgerError;
pub use files::Reservation;
pub use settings::Settings;
