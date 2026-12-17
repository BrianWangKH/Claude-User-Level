//! The worker grant of a mutation run: the suite ledger grants up to `wanted` workers (coverage-gate-core's take_workers,
//! which the mutants share), and the granted workers are the slots the mutants run in. The reservation holds them until
//! the caller drops it. Fails closed: a ledger or settings error is an error of the run, never a guessed count.

use coverage_gate_core::HomeConfig;
use gate_runner_core::ledger::{Clock, Grant, Ledger, Reservation};
use std::path::Path;

/// Grants up to `wanted` workers from the ledger of `home`, reading CPUs from `cpus` (None: this process's) and memory
/// from `meminfo`. Waits as the ledger's settings say, then grants anyway (`waited`), as take_workers does.
pub fn take<C: Clock>(home: &HomeConfig, meminfo: &Path, cpus: Option<u64>, wanted: u64, clock: &mut C) -> Result<Reservation, String> {
    let settings = home.ledger_settings().map_err(|e| format!("the worker count can't be worked out: {e}"))?;
    let ledger = Ledger::new(settings, meminfo.to_path_buf());
    let grant = Grant { wanted, cpus, extra_kb: 0, wait_max: None };
    let reservation = ledger
        .reserve(clock, &grant)
        .map_err(|e| format!("the worker count can't be worked out: {e}"))?;
    if reservation.waited {
        eprintln!("mutation-scan: not even one worker fit next to the suites running now; running with {} anyway", reservation.workers);
    }
    Ok(reservation)
}
