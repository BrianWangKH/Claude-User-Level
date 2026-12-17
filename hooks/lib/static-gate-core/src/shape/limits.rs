//! Limit lookup: global and per-language shape limits, validated.

use super::*;

pub type ShapeLimits = BTreeMap<String, usize>;

/// The per-function limits (the home's `quality` section); each applies only to the languages whose profile lists
/// its rule in `own_rules`.
pub const FUNCTION_LIMITS: [&str; 3] = ["function_lines_max", "params_max", "nesting_max"];

/// The shape limits of one language: the global limits with the language's override applied.
///
/// # Errors
///
/// A required limit is missing, not a positive integer, or a dup limit is out of range.
pub fn limits_for(global: &Value, language: &str) -> Result<ShapeLimits, RuleError> {
    limits_for_override(
        global,
        global.get("language_limits").and_then(|v| v.get(language)),
    )
}

/// The shape limits with an optional per-language override object applied over the global limits.
///
/// # Errors
///
/// A required limit is missing, not a positive integer, or a dup limit is out of range.
pub fn limits_for_override(
    global: &Value,
    override_values: Option<&Value>,
) -> Result<ShapeLimits, RuleError> {
    let mut values = global.clone();
    if let Some(per_language) = override_values.and_then(Value::as_object) {
        if let Some(obj) = values.as_object_mut() {
            obj.extend(per_language.clone());
        }
    }
    let mut result = ShapeLimits::new();
    result.insert("ccn_max".into(), required_positive(&values, "ccn_max")?);
    result.insert("wmc_max".into(), required_positive(&values, "wmc_max")?);
    for key in FUNCTION_LIMITS {
        result.insert(key.into(), required_positive(&values, key)?);
    }
    for (key, low, high) in DUP_LIMITS {
        let n = values
            .get(key)
            .and_then(Value::as_u64)
            .filter(|n| *n >= low && high.is_none_or(|h| *n <= h))
            .ok_or_else(|| {
                RuleError::InvalidConfig(format!(
                    "limit {key} must be an integer from {low}{}",
                    high.map(|h| format!(" to {h}")).unwrap_or_default()
                ))
            })?;
        result.insert(
            key.into(),
            usize::try_from(n)
                .map_err(|_| RuleError::InvalidConfig(format!("limit {key} too large")))?,
        );
    }
    Ok(result)
}

pub(super) fn required_positive(values: &Value, key: &str) -> Result<usize, RuleError> {
    values
        .get(key)
        .and_then(Value::as_u64)
        .filter(|n| *n > 0)
        .and_then(|n| usize::try_from(n).ok())
        .ok_or_else(|| RuleError::InvalidConfig(format!("limit {key} must be a positive integer")))
}
