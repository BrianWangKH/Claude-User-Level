//! Offline freshness, with checked time arithmetic (an overflow is an error, never a panic).
//! - OSV DB and advisory-db: the sync marker `<store>/.synced-at`, the sync time in Unix seconds
//!   (decimal text). Not file mtimes: any later touch would make an old store look fresh.
//! - GuardDog lists: the list's own `downloaded_timestamp` (Unix seconds).

use crate::clock::Clock;
use serde_json::Value;
use std::fs;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The sync marker's file name inside a store; this name is its contract.
pub const SYNC_MARKER: &str = ".synced-at";

/// Fails when the marker is missing, unreadable, not an integer, in the future, or older than `limit`.
pub fn check_synced(dir: &Path, limit: Duration, clock: &dyn Clock) -> Result<(), String> {
    let marker = dir.join(SYNC_MARKER);
    let text = fs::read_to_string(&marker)
        .map_err(|e| format!("store {} has no readable {SYNC_MARKER} ({e})", dir.display()))?;
    let secs: u64 = text
        .trim()
        .parse()
        .map_err(|_| format!("{} does not hold Unix seconds", marker.display()))?;
    let synced = UNIX_EPOCH
        .checked_add(Duration::from_secs(secs))
        .ok_or_else(|| format!("{} is out of range", marker.display()))?;
    check_age(synced, limit, clock, &format!("store {}", dir.display()), "synced")
}

/// Fails when the list file is missing, has no integer `downloaded_timestamp`, is from the
/// future, or is older than `limit`.
pub fn check_list_timestamp(path: &Path, limit: Duration, clock: &dyn Clock) -> Result<(), String> {
    let text = fs::read_to_string(path)
        .map_err(|e| format!("list {} can't be read ({e})", path.display()))?;
    let value: Value = serde_json::from_str(&text)
        .map_err(|e| format!("list {} is not JSON ({e})", path.display()))?;
    let stamp = value
        .get("downloaded_timestamp")
        .and_then(Value::as_u64)
        .ok_or_else(|| format!("list {} has no integer downloaded_timestamp", path.display()))?;
    let downloaded = UNIX_EPOCH
        .checked_add(Duration::from_secs(stamp))
        .ok_or_else(|| format!("list {} has a downloaded_timestamp out of range", path.display()))?;
    check_age(downloaded, limit, clock, &format!("list {}", path.display()), "downloaded")
}

fn check_age(at: SystemTime, limit: Duration, clock: &dyn Clock, what: &str, verb: &str) -> Result<(), String> {
    let age = clock
        .now()
        .duration_since(at)
        .map_err(|_| format!("{what} has a {verb} time in the future"))?;
    if age > limit {
        return Err(format!(
            "{what} is stale: {verb} {} s ago, limit {} s",
            age.as_secs(),
            limit.as_secs()
        ));
    }
    Ok(())
}
