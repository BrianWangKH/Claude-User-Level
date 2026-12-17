//! Limit checks.

use super::*;

pub(crate) fn validate_limits(limits: &Value) -> Result<()> {
    for key in ["ccn_max", "wmc_max", "function_lines_max", "params_max", "nesting_max"] {
        let n = number(limits, key)?;
        if n <= 0 {
            return Err(Error::Config(format!(
                "limit {key} must be a positive integer, got {n}"
            )));
        }
    }
    for (key, low, high) in [
        ("dup_window_lines", 2, i64::MAX),
        ("dup_common_pct", 1, 100),
        ("dup_common_min_files_count", 1, i64::MAX),
    ] {
        let n = number(limits, key)?;
        if n < low || n > high {
            return Err(Error::Config(format!(
                "limit {key} must be in range {low}..={high}, got {n}"
            )));
        }
    }
    Ok(())
}

pub(crate) fn number(value: &Value, key: &str) -> Result<i64> {
    value
        .get(key)
        .and_then(Value::as_i64)
        .ok_or_else(|| Error::Config(format!("limit {key} must be an integer")))
}
