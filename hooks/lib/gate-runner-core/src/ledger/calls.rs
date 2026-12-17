//! The ledger's calls (`suite_ledger.py` peek, reserve, reserveAll, hold). A grant counts the live reservations under the
//! lock; with no fit it re-reads them every poll until one fits or the wait is over. After the wait a grant is made
//! anyway (waited), except that `extra_kb` with no room is `NoRoom`.

use super::clock::Clock;
use super::error::LedgerError;
use super::files::{ledger_lock, live_held, write_reservation, Reservation};
use super::parse::MEMINFO;
use super::settings::Settings;
use std::path::PathBuf;
use std::time::Duration;

/// A reserve call: up to `wanted` workers. `cpus` None is the CPUs this process may use; `wait_max` None is the
/// setting's `suite_ledger_wait_max_seconds`; `extra_kb` is memory held besides the workers.
#[derive(Clone, Debug)]
pub struct Grant {
    pub wanted: u64,
    pub cpus: Option<u64>,
    pub extra_kb: u64,
    pub wait_max: Option<Duration>,
}

impl Grant {
    #[must_use]
    pub fn new(wanted: u64) -> Grant {
        Grant { wanted, cpus: None, extra_kb: 0, wait_max: None }
    }
}

/// A `reserve_all` call: exactly `n` workers, all of them fitting in memory and in the free CPUs. `memory_workers`
/// (at least `n`) is the memory side when it differs from the CPU side (a fixed -n under a cgroup's CPU cap).
#[derive(Clone, Debug)]
pub struct Fixed {
    pub n: u64,
    pub memory_workers: Option<u64>,
    pub cpus: Option<u64>,
    pub wait_max: Option<Duration>,
}

impl Fixed {
    #[must_use]
    pub fn new(n: u64) -> Fixed {
        Fixed { n, memory_workers: None, cpus: None, wait_max: None }
    }
}

/// What one claim asks for, after the public call has checked it (claim.rs).
pub(super) struct Request {
    pub(super) wanted: u64,
    pub(super) all_of_it: bool,
    pub(super) cpus: Option<u64>,
    pub(super) extra_kb: u64,
    pub(super) memory_workers: Option<u64>,
    pub(super) wait_max: Option<Duration>,
}

/// The ledger of one machine's directory and meminfo, with its settings.
pub struct Ledger {
    pub(super) settings: Settings,
    pub(super) meminfo: PathBuf,
}

impl Ledger {
    #[must_use]
    pub fn new(settings: Settings, meminfo: PathBuf) -> Ledger {
        Ledger { settings, meminfo }
    }

    /// A ledger that reads the machine's /proc/meminfo.
    #[must_use]
    pub fn system(settings: Settings) -> Ledger {
        Ledger::new(settings, PathBuf::from(MEMINFO))
    }

    /// The workers a reserve would be granted now, at least 1; nothing is reserved and nothing waits (peek).
    ///
    /// # Errors
    ///
    /// Returns `LedgerError::Host` when the meminfo file can't be read, or when `cpus` is None and the CPU list can't
    /// be read. Returns `LedgerError::Io` when the ledger lock or the reservation files can't be used.
    pub fn peek(&self, wanted: u64, cpus: Option<u64>) -> Result<u64, LedgerError> {
        let mem = self.read_mem()?;
        let _lock = ledger_lock(&self.settings.dir)?;
        Ok(self.fit_now(wanted, false, mem, cpus, 0)?.max(1))
    }

    /// Holds a count already chosen: counted by every later grant, never waited for or cut (hold).
    ///
    /// # Errors
    ///
    /// Returns `LedgerError::Io` when the ledger lock, the live reservations or the new reservation file can't be used.
    pub fn hold(&self, workers: u64) -> Result<Reservation, LedgerError> {
        let _lock = ledger_lock(&self.settings.dir)?;
        live_held(&self.settings.dir, self.settings.worker_kb)?;
        Ok(write_reservation(&self.settings.dir, workers, self.settings.worker_kb, 0)?)
    }

    /// Grants and holds up to `grant.wanted` workers (reserve).
    ///
    /// # Errors
    ///
    /// Returns `LedgerError::NoRoom` when `grant.extra_kb` is held and no worker fits after the wait. Otherwise the
    /// errors of [`Ledger::peek`]: `Host` for the meminfo file or the CPU list, `Io` for the ledger files.
    pub fn reserve<C: Clock>(&self, clock: &mut C, grant: &Grant) -> Result<Reservation, LedgerError> {
        self.claim(
            clock,
            &Request {
                wanted: grant.wanted,
                all_of_it: false,
                cpus: grant.cpus,
                extra_kb: grant.extra_kb,
                memory_workers: None,
                wait_max: grant.wait_max,
            },
        )
    }

    /// Holds exactly `fixed.n` workers, waiting until all of them fit (reserveAll).
    ///
    /// # Errors
    ///
    /// Returns `LedgerError::Usage` when `fixed.n` is below 1 or `memory_workers` is below `fixed.n`. Otherwise the
    /// `Host` and `Io` errors of [`Ledger::peek`].
    pub fn reserve_all<C: Clock>(&self, clock: &mut C, fixed: &Fixed) -> Result<Reservation, LedgerError> {
        if fixed.n < 1 {
            return Err(LedgerError::Usage(format!("reserveAll needs a worker count of 1 or more, got {}", fixed.n)));
        }
        if let Some(memory) = fixed.memory_workers.filter(|&m| m < fixed.n) {
            return Err(LedgerError::Usage(format!(
                "reserveAll: memoryWorkers {memory} is below the worker count {}",
                fixed.n
            )));
        }
        self.claim(
            clock,
            &Request {
                wanted: fixed.n,
                all_of_it: true,
                cpus: fixed.cpus,
                extra_kb: 0,
                memory_workers: fixed.memory_workers,
                wait_max: fixed.wait_max,
            },
        )
    }
}
