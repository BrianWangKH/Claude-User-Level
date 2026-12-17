//! Typed reads of the home config's values, the one place the gate crates check a value's type and range.
//!
//! The rules are config/homeconfig.py's per-value rules (`_category`, `_invalid`): a value has the JSON type of the
//! value home.json holds, a number is finite and 0 or more, and a whole number is written without a fraction (300 and
//! 300.0 are the same whole number, as in Python). A reader adds the range it needs on top (`min`, `max`). Every error
//! names the dotted key path, so one bad value gives the same text in every gate: `<path> <problem>`.

use serde_json::{Map, Value};
use std::fmt;

/// A home config value that can't be used: the dotted key path (section first) and what is wrong with it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ValueError {
    /// The dotted key path used in the error message.
    pub path: String,
    /// The problem, e.g. `must be a whole number`.
    pub why: String,
}

impl ValueError {
    fn new(path: &str, why: impl Into<String>) -> ValueError {
        ValueError { path: path.to_string(), why: why.into() }
    }
}

impl fmt::Display for ValueError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}", self.path, self.why)
    }
}

impl std::error::Error for ValueError {}

impl From<ValueError> for String {
    fn from(error: ValueError) -> String {
        error.to_string()
    }
}

/// The value at `path` in `parent`: the last segment of the dotted `path` is the key, and a missing key is an error.
///
/// # Errors
///
/// Returns an error when `parent` has no key named by the last segment of `path`.
pub fn field<'a>(parent: &'a Map<String, Value>, path: &str) -> Result<&'a Value, ValueError> {
    let key = path.rsplit('.').next().unwrap_or(path);
    parent.get(key).ok_or_else(|| ValueError::new(path, "is missing"))
}

/// A whole number of at least `min` (and at most `max` when given) at `path` in `parent`.
///
/// # Errors
///
/// Returns the error of [`field`] when the key is missing, or the error of [`as_whole`] when the value is not a whole number in range.
pub fn whole(parent: &Map<String, Value>, path: &str, min: u64, max: Option<u64>) -> Result<u64, ValueError> {
    as_whole(field(parent, path)?, path, min, max)
}

/// `whole` for a value already in hand (a value that came from another source than `parent`, under the name `path`).
///
/// # Errors
///
/// Returns an error when the value is not a whole number, is below `min`, or is above `max` when given.
pub fn as_whole(value: &Value, path: &str, min: u64, max: Option<u64>) -> Result<u64, ValueError> {
    let Value::Number(number) = value else {
        return Err(ValueError::new(path, "must be a whole number"));
    };
    let n = if let Some(n) = number.as_u64() {
        n
    } else {
        let f = number.as_f64().filter(|f| f.is_finite() && f.fract() == 0.0);
        match f {
            None => return Err(ValueError::new(path, "must be a whole number")),
            Some(f) if f < 0.0 => return Err(ValueError::new(path, format!("must be at least {min}"))),
            // 2^64 as f64: the first value a u64 can't hold.
            Some(f) if f >= 18_446_744_073_709_551_616.0 => {
                return Err(ValueError::new(path, format!("must be at most {}", max.unwrap_or(u64::MAX))))
            }
            // f is a whole number in 0..2^64 here; its exact decimal digits are the u64 value. abs() turns -0.0 into 0.0.
            Some(f) => format!("{:.0}", f.abs())
                .parse::<u64>()
                .map_err(|_| ValueError::new(path, "must be a whole number"))?,
        }
    };
    if n < min {
        return Err(ValueError::new(path, format!("must be at least {min}")));
    }
    if let Some(max) = max.filter(|max| n > *max) {
        return Err(ValueError::new(path, format!("must be at most {max}")));
    }
    Ok(n)
}

/// The text at `path` in `parent` (an empty string is a string: a reader that needs a non-empty one checks it).
///
/// # Errors
///
/// Returns the error of [`field`] when the key is missing, or an error when the value is not a string.
pub fn text<'a>(parent: &'a Map<String, Value>, path: &str) -> Result<&'a str, ValueError> {
    field(parent, path)?.as_str().ok_or_else(|| ValueError::new(path, "must be a string"))
}

/// The true-or-false value at `path` in `parent`.
///
/// # Errors
///
/// Returns the error of [`field`] when the key is missing, or an error when the value is not a boolean.
pub fn flag(parent: &Map<String, Value>, path: &str) -> Result<bool, ValueError> {
    field(parent, path)?.as_bool().ok_or_else(|| ValueError::new(path, "must be true or false"))
}

/// The list at `path` in `parent`. Its items are not checked (the config rule for a list is that it is one).
///
/// # Errors
///
/// Returns the error of [`field`] when the key is missing, or an error when the value is not a list.
pub fn list<'a>(parent: &'a Map<String, Value>, path: &str) -> Result<&'a [Value], ValueError> {
    field(parent, path)?.as_array().map(Vec::as_slice).ok_or_else(|| ValueError::new(path, "must be a list"))
}

/// The list of strings at `path` in `parent`: every item must be a string (a reader's rule, on top of the list rule).
///
/// # Errors
///
/// Returns the error of [`list`] when the value is not a list, or an error when any item is not a string.
pub fn strings(parent: &Map<String, Value>, path: &str) -> Result<Vec<String>, ValueError> {
    list(parent, path)?
        .iter()
        .map(|item| item.as_str().map(str::to_string).ok_or_else(|| ValueError::new(path, "must hold strings")))
        .collect()
}

/// The object at `path` in `parent`.
///
/// # Errors
///
/// Returns the error of [`field`] when the key is missing, or an error when the value is not an object.
pub fn object<'a>(parent: &'a Map<String, Value>, path: &str) -> Result<&'a Map<String, Value>, ValueError> {
    field(parent, path)?.as_object().ok_or_else(|| ValueError::new(path, "must be an object"))
}
