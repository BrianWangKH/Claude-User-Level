//! The time source and the sleep of the ledger's wait, injected: the grant reads `now` for its deadline and calls
//! `sleep` between polls, so a test controls both and no call reads a hard-coded clock.

use std::thread;
use std::time::{Duration, Instant};

pub trait Clock {
    /// Monotonic time since a fixed origin; only differences matter.
    fn now(&self) -> Duration;
    /// Waits for `for_how_long` before the next poll.
    fn sleep(&mut self, for_how_long: Duration);
}

/// The process's real clock: `now` counts from when it was started, `sleep` is `thread::sleep`.
pub struct SystemClock {
    start: Instant,
}

impl SystemClock {
    #[must_use]
    pub fn start() -> SystemClock {
        SystemClock { start: Instant::now() }
    }
}

impl Clock for SystemClock {
    fn now(&self) -> Duration {
        self.start.elapsed()
    }

    fn sleep(&mut self, for_how_long: Duration) {
        thread::sleep(for_how_long);
    }
}
