//! The claim loop of a grant (`suite_ledger.py` claim, fitNow): under the ledger's lock, count the live reservations and
//! grant when they fit, or when the wait is over; otherwise release the lock, sleep one poll, and read again.

use super::calls::{Ledger, Request};
use super::clock::Clock;
use super::error::LedgerError;
use super::files::{ledger_lock, live_held, write_reservation, Reservation};
use super::maths::{cpu_free, cpu_grant, grant_for};
use super::parse::{cpu_count, read_meminfo};

impl Ledger {
    pub(super) fn read_mem(&self) -> Result<(u64, u64), LedgerError> {
        read_meminfo(&self.meminfo).map_err(LedgerError::Host)
    }

    /// The claim loop (claim): read the host and the ledger under the lock; grant when it fits, or when the wait is
    /// over; otherwise sleep one poll with the lock released.
    pub(super) fn claim<C: Clock>(&self, clock: &mut C, req: &Request) -> Result<Reservation, LedgerError> {
        let s = &self.settings;
        let held_kb = req.extra_kb + req.memory_workers.map_or(0, |m| (m - req.wanted) * s.worker_kb);
        let deadline = clock.now() + req.wait_max.unwrap_or(s.wait_max);
        loop {
            let mem = self.read_mem()?;
            let granted = {
                let _lock = ledger_lock(&s.dir)?;
                let fit = self.fit_now(req.wanted, req.all_of_it, mem, req.cpus, held_kb)?;
                let needed = if req.all_of_it { req.wanted } else { 1 };
                let fits = fit >= needed;
                let waited = !fits && clock.now() >= deadline;
                if waited && req.extra_kb > 0 {
                    return Err(LedgerError::NoRoom(format!(
                        "no worker fits next to {} KB held besides the workers (the suite's temporary files in memory) \
                         and the suites running now, after the wait",
                        req.extra_kb
                    )));
                }
                if fits || waited {
                    let workers = if req.all_of_it { req.wanted } else { fit.max(1) };
                    let mut reservation = write_reservation(&s.dir, workers, s.worker_kb, held_kb)?;
                    reservation.waited = waited;
                    Some(reservation)
                } else {
                    None
                }
            };
            if let Some(reservation) = granted {
                return Ok(reservation);
            }
            clock.sleep(s.poll);
        }
    }

    /// The workers of `wanted` that fit now in memory and in the CPUs (fitNow); 0 when not even one does. `all_of_it`
    /// may take every free CPU (reserveAll), else only the grant's share of them. Call under the lock.
    pub(super) fn fit_now(
        &self,
        wanted: u64,
        all_of_it: bool,
        mem: (u64, u64),
        cpus: Option<u64>,
        extra_kb: u64,
    ) -> Result<u64, LedgerError> {
        let s = &self.settings;
        let (reserved_kb, held_workers) = live_held(&s.dir, s.worker_kb)?;
        let memory_fit = grant_for(wanted, mem.0, mem.1, reserved_kb, s.share, s.worker_kb, extra_kb);
        let cpus = match cpus {
            Some(count) => count,
            None => cpu_count().map_err(LedgerError::Host)?,
        };
        let free = cpu_free(cpus, held_workers);
        let cpu_fit = if all_of_it { free } else { cpu_grant(free, s.cpu_share) };
        Ok(memory_fit.min(cpu_fit))
    }
}
