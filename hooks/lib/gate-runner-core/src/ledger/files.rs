//! The ledger's files (`suite_ledger.py` ledgerLock, liveHeld, heldBy, writeReservation, release). One lock file guards the
//! directory; each reservation is a JSON file whose flock the owner holds while it lives. A file whose lock can be taken
//! belongs to an owner that ended without removing it, so it is dropped. Every call that counts the live files runs
//! under the lock (`LockGuard`).

use super::error::LedgerError;
use serde_json::{json, Value};
use std::fmt::Write as _;
use std::fs::{self, File, OpenOptions, TryLockError};
use std::io::{self, Read, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::process;

const LOCK_NAME: &str = "ledger.lock";
const SUFFIX: &str = ".json";

/// The ledger's lock, held while the guard lives (ledgerLock). Released when dropped.
pub struct LockGuard {
    _file: File,
}

/// Takes the ledger's lock in `dir`, creating the directory and the lock file (blocking, as Python's flock does).
///
/// # Errors
///
/// Returns an `io::Error` when the directory can't be created, the lock file can't be opened, or the lock can't be taken.
pub fn ledger_lock(dir: &Path) -> io::Result<LockGuard> {
    fs::create_dir_all(dir)?;
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false) // the lock file's content is never read: it only carries the flock
        .mode(0o600)
        .open(dir.join(LOCK_NAME))?;
    file.lock()?;
    Ok(LockGuard { _file: file })
}

/// A granted or held reservation: `workers` (and `waited` when it was granted with no room after the wait). The file
/// is removed when the reservation is dropped; its flock is released with the descriptor.
#[derive(Debug)]
pub struct Reservation {
    pub workers: u64,
    pub waited: bool,
    path: PathBuf,
    lock: File,
}

impl Drop for Reservation {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.path);
    }
}

/// (kB, workers) a live reservation file records (heldBy). Unreadable: one worker and `worker_kb` of memory. A worker
/// count that is missing or not a whole number of 1 or more is worked out from kB: kb / `worker_kb`, at least 1.
pub fn held_by(path: &Path, worker_kb: u64) -> (u64, u64) {
    let unreadable = (worker_kb, 1);
    let Some(data) = fs::read_to_string(path).ok().and_then(|text| serde_json::from_str::<Value>(&text).ok()) else {
        return unreadable;
    };
    let Some(kb) = data.get("kb").and_then(Value::as_u64) else {
        return unreadable;
    };
    let workers = data.get("workers").and_then(Value::as_u64).filter(|&w| w >= 1);
    (kb, workers.unwrap_or((kb / worker_kb).max(1)))
}

/// (kB, workers) the live reservations in `dir` hold; a file whose lock is free is removed. Call under the lock.
///
/// # Errors
///
/// Returns `LedgerError::Io` when `dir` can't be read, or a reservation file can't be opened (other than being
/// missing) or its lock can't be tested.
pub fn live_held(dir: &Path, worker_kb: u64) -> Result<(u64, u64), LedgerError> {
    let (mut kb_total, mut workers_total) = (0_u64, 0_u64);
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if !entry.file_name().to_str().is_some_and(|name| name.ends_with(SUFFIX)) {
            continue;
        }
        let path = entry.path();
        let file = match File::open(&path) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
        };
        match file.try_lock() {
            Ok(()) => {
                let _ = fs::remove_file(&path); // its owner is gone
            }
            Err(TryLockError::WouldBlock) => {
                let (kb, workers) = held_by(&path, worker_kb);
                kb_total += kb;
                workers_total += workers;
            }
            Err(TryLockError::Error(error)) => return Err(error.into()),
        }
    }
    Ok((kb_total, workers_total))
}

/// A new reservation of `workers` (and `extra_kb` besides) in `dir`, created exclusively and locked. Call under the
/// lock. A file that can't be written is removed again (Reservation's drop).
///
/// # Errors
///
/// Returns an `io::Error` when the file can't be created exclusively, locked or written, or when /dev/urandom can't
/// be read for its name.
pub fn write_reservation(dir: &Path, workers: u64, worker_kb: u64, extra_kb: u64) -> io::Result<Reservation> {
    let path = dir.join(format!("{}-{}{SUFFIX}", process::id(), random_hex()?));
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)?;
    let mut reservation = Reservation { workers, waited: false, path, lock: file };
    reservation.lock.lock()?;
    let data = json!({"kb": workers * worker_kb + extra_kb, "workers": workers, "pid": process::id()}).to_string();
    reservation.lock.write_all(data.as_bytes())?;
    Ok(reservation)
}

/// 32 hex digits from /dev/urandom: the unique part of a reservation's file name (Python's uuid4).
fn random_hex() -> io::Result<String> {
    let mut bytes = [0_u8; 16];
    File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    let mut hex = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        // Writing to a String never fails.
        let _ = write!(hex, "{b:02x}");
    }
    Ok(hex)
}
