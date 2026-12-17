//! The timeout of one mutant run. The baseline's seconds are scaled by its worker count over
//! the run's, but never down (a run with fewer workers is slower for reasons that aren't the mutant), then the timeout
//! is the larger of scaled x mutation_timeout_factor and scaled + mutation_timeout_min_extra_seconds. Pure.

use crate::config::RunLimits;
use std::time::Duration;

/// The timeout of a run with `run_workers` processes, after a baseline that took `seconds` with `baseline_workers`.
pub fn mutant_timeout(seconds: f64, limits: &RunLimits, baseline_workers: u64, run_workers: u64) -> Result<Duration, String> {
    if !(seconds.is_finite() && seconds >= 0.0) {
        return Err(format!("the baseline seconds must be a number of 0 or more, got {seconds}"));
    }
    if baseline_workers == 0 || run_workers == 0 {
        return Err("a worker count must be 1 or more".to_string());
    }
    let scaled = seconds * (baseline_workers as f64 / run_workers as f64).max(1.0);
    let total = (scaled * limits.timeout_factor).max(scaled + limits.timeout_min_extra_seconds);
    Duration::try_from_secs_f64(total).map_err(|e| format!("the mutant timeout {total} s is not usable ({e})"))
}
