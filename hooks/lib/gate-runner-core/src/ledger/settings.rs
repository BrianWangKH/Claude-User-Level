//! The ledger's settings (`suite_ledger.py` settings): the hooks section of config/home.json, already merged with
//! config/local.json by the caller, checked key by key. The caller passes that section's JSON value and the user id
//! that fills {uid} in `suite_ledger_dir`. Whole numbers and text are read with the shared rules of `config_values`.

use super::error::LedgerError;
use crate::config_values::{self, ValueError};
use serde_json::{Map, Value};
use std::path::PathBuf;
use std::time::Duration;

/// The values one ledger reads (module doc).
#[derive(Clone, Debug, PartialEq)]
pub struct Settings {
    /// `suite_memory_share_factor`, in (0, 1].
    pub share: f64,
    /// `suite_cpu_share_factor`, in (0, 1].
    pub cpu_share: f64,
    /// `suite_worker_memory_kb`, a positive whole number of kB.
    pub worker_kb: u64,
    /// `suite_ledger_poll_seconds`, positive.
    pub poll: Duration,
    /// `suite_ledger_wait_max_seconds`, 0 or more.
    pub wait_max: Duration,
    /// `suite_ledger_dir` with {uid} replaced.
    pub dir: PathBuf,
}

/// The ledger's settings from the hooks section; a missing or out-of-range key is refused, named.
///
/// # Errors
///
/// Returns `LedgerError::Settings` naming the key when a key is missing, has the wrong type, or is out of range, or
/// when `suite_ledger_dir` holds a brace other than the `{uid}` placeholder.
pub fn from_hooks(hooks: &Value, uid: u32) -> Result<Settings, LedgerError> {
    let none = Map::new();
    let hooks = hooks.as_object().unwrap_or(&none);
    let dir = text(hooks, "suite_ledger_dir")?.replace("{uid}", &uid.to_string());
    if dir.contains(['{', '}']) {
        return Err(bad("suite_ledger_dir", "may hold only the {uid} placeholder", &dir));
    }
    Ok(Settings {
        share: fraction(hooks, "suite_memory_share_factor")?,
        cpu_share: fraction(hooks, "suite_cpu_share_factor")?,
        worker_kb: whole(hooks, "suite_worker_memory_kb")?,
        poll: seconds(hooks, "suite_ledger_poll_seconds", true)?,
        wait_max: seconds(hooks, "suite_ledger_wait_max_seconds", false)?,
        dir: PathBuf::from(dir),
    })
}

/// The key's path in the home config: the hooks section then the key.
fn path(key: &str) -> String {
    format!("hooks.{key}")
}

fn settings_error(error: &ValueError) -> LedgerError {
    LedgerError::Settings(error.to_string())
}

fn value<'a>(hooks: &'a Map<String, Value>, key: &str) -> Result<&'a Value, LedgerError> {
    config_values::field(hooks, &path(key)).map_err(|error| settings_error(&error))
}

fn bad(key: &str, why: &str, got: impl std::fmt::Display) -> LedgerError {
    LedgerError::Settings(format!("{} {why}, got {got}", path(key)))
}

fn fraction(hooks: &Map<String, Value>, key: &str) -> Result<f64, LedgerError> {
    let raw = value(hooks, key)?;
    match raw.as_f64() {
        Some(share) if share > 0.0 && share <= 1.0 => Ok(share),
        _ => Err(bad(key, "must be a number in (0, 1]", raw)),
    }
}

fn whole(hooks: &Map<String, Value>, key: &str) -> Result<u64, LedgerError> {
    config_values::whole(hooks, &path(key), 1, None).map_err(|error| settings_error(&error))
}

/// A duration in seconds: positive (`strictly`) or 0 or more.
fn seconds(hooks: &Map<String, Value>, key: &str, strictly: bool) -> Result<Duration, LedgerError> {
    let raw = value(hooks, key)?;
    let secs = raw.as_f64().filter(|s| if strictly { *s > 0.0 } else { *s >= 0.0 });
    let rule = if strictly { "must be positive" } else { "must be 0 or more" };
    secs.and_then(|s| Duration::try_from_secs_f64(s).ok()).ok_or_else(|| bad(key, rule, raw))
}

fn text<'a>(hooks: &'a Map<String, Value>, key: &str) -> Result<&'a str, LedgerError> {
    config_values::text(hooks, &path(key)).map_err(|error| settings_error(&error))
}
