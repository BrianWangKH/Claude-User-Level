//! Home config sections, local overrides and the TEST-mode rules.

use super::*;
use gate_runner_core::config_merge;

pub(crate) fn read_json(path: &Path) -> Result<Value> {
    let text = fs::read_to_string(path)
        .map_err(|e| Error::Config(format!("{}: can't read ({e})", path.display())))?;
    serde_json::from_str(&text)
        .map_err(|e| Error::Config(format!("{}: not valid JSON ({e})", path.display())))
}

pub(crate) fn settings(home: &Path, section: &str) -> Result<(Value, Value)> {
    let all = read_json(&home.join(HOME_CONFIG))?;
    let object = all.as_object().ok_or_else(|| {
        Error::Config(format!(
            "{}: must be a JSON object of sections",
            home.join(HOME_CONFIG).display()
        ))
    })?;
    // The same sections, in the same order, as homeconfig.SECTIONS (config/homeconfig.py).
    let known = [
        "budget",
        "flow",
        "quality",
        "prices",
        "toolchains",
        "gate_sandbox",
        "auto_merge_hold",
        "hooks",
        "security_gate",
        "lint_gate",
        "driver",
    ];
    for name in known {
        if !object.get(name).is_some_and(Value::is_object) {
            return Err(Error::Config(format!(
                "{}: section {name} missing or not an object",
                home.join(HOME_CONFIG).display()
            )));
        }
    }
    if let Some(name) = object
        .keys()
        .find(|k| !k.starts_with('_') && !known.contains(&k.as_str()))
    {
        return Err(Error::Config(format!(
            "{}: unknown section {name}",
            home.join(HOME_CONFIG).display()
        )));
    }
    if let Ok(registry) = read_json(&home.join("config/registry/rules.json")) {
        if let (Some(timeouts), Some(ceilings)) = (
            all.pointer("/quality/hook_timeouts")
                .and_then(Value::as_object),
            registry
                .get("hook_ceilings_seconds")
                .and_then(Value::as_object),
        ) {
            for (key, timeout) in timeouts {
                let Some(maximum) = ceilings.get(key).and_then(Value::as_f64) else {
                    return Err(Error::Config(format!(
                        "{}: quality.hook_timeouts.{key} has no settings.json ceiling",
                        home.join(HOME_CONFIG).display()
                    )));
                };
                if timeout.as_f64().is_some_and(|value| value > maximum) {
                    return Err(Error::Config(format!("{}: quality.hook_timeouts.{key} is above its settings.json ceiling {maximum} s", home.join(HOME_CONFIG).display())));
                }
            }
        }
    }
    let defaults = all
        .get(section)
        .cloned()
        .ok_or_else(|| Error::Config(format!("home config missing {section}")))?;
    let mode = config_merge::mode(home).map_err(Error::Config)?;
    let mode = mode.as_str();
    let mut value = defaults.clone();
    if let Some(local) = config_merge::local(home).map_err(Error::Config)? {
        let local_path = config_merge::local_path(home).map_err(Error::Config)?.unwrap_or_default();
        if let Some(override_value) = local.get(section) {
            let mut problems = Vec::new();
            let validated = validate_local(override_value, &defaults, section, home, &mut problems);
            if mode == "TEST" && !problems.is_empty() {
                return Err(Error::Config(format!(
                    "{}: {} — config mode TEST refuses instead of using the home value",
                    local_path.display(),
                    problems.join("; ")
                )));
            }
            if let Some(validated) = validated {
                config_merge::merge_over(&mut value, &validated);
            }
        }
        if mode == "TEST" {
            if let Some(name) = local.as_object().and_then(|object| {
                object.keys().find(|k| {
                    !k.starts_with('_')
                        && !known.contains(&k.as_str())
                        && !["env", "path-refs", "state-registry", "events", "rules", "session-logs"]
                            .contains(&k.as_str())
                })
            }) {
                return Err(Error::Config(format!("{}: {name} invalid (no such section in home.json) — config mode TEST refuses instead of using the home value", local_path.display())));
            }
        }
    }
    Ok((value, all))
}

pub(crate) fn validate_local(
    value: &Value,
    base: &Value,
    path: &str,
    home: &Path,
    problems: &mut Vec<String>,
) -> Option<Value> {
    let (Some(over), Some(base_obj)) = (value.as_object(), base.as_object()) else {
        if local_value_valid(value, base) {
            return Some(value.clone());
        }
        problems.push(format!("{path} has an invalid type or value"));
        return None;
    };
    let mut accepted = Map::new();
    for (key, child) in over {
        if key.starts_with('_') {
            continue;
        }
        let child_path = format!("{path}.{key}");
        if is_renamed_quality_key(&child_path) {
            problems.push(format!("{child_path} was renamed"));
            continue;
        }
        let Some(old) = base_obj.get(key) else {
            problems.push(format!("{child_path} is not a home.json key"));
            continue;
        };
        if let Some(valid) = validate_local(child, old, &child_path, home, problems) {
            accepted.insert(key.clone(), valid);
        }
    }
    if path == "quality.hook_timeouts" {
        if let Ok(registry) = read_json(&home.join("config/registry/rules.json")) {
            if let Some(ceilings) = registry
                .get("hook_ceilings_seconds")
                .and_then(Value::as_object)
            {
                let above: Vec<String> = accepted
                    .iter()
                    .filter_map(|(key, value)| {
                        let (Some(n), Some(max)) =
                            (value.as_f64(), ceilings.get(key).and_then(Value::as_f64))
                        else {
                            return None;
                        };
                        (n > max).then(|| {
                            problems.push(format!(
                                "{path}.{key} is above its settings.json ceiling {max} s"
                            ));
                            key.clone()
                        })
                    })
                    .collect();
                for key in above {
                    accepted.remove(&key);
                }
            }
        }
    }
    Some(Value::Object(accepted))
}

pub(crate) fn local_value_valid(value: &Value, base: &Value) -> bool {
    match (value, base) {
        (Value::Null, Value::Null)
        | (Value::Bool(_), Value::Bool(_))
        | (Value::String(_), Value::String(_))
        | (Value::Array(_), Value::Array(_))
        | (Value::Object(_), Value::Object(_)) => true,
        (Value::Number(n), Value::Number(b)) => {
            let (Some(n), Some(b)) = (n.as_f64(), b.as_f64()) else {
                return false;
            };
            n.is_finite() && (b < 0.0 || n >= 0.0) && (!(b.fract() == 0.0) || n.fract() == 0.0)
        }
        _ => false,
    }
}

pub(crate) fn is_renamed_quality_key(path: &str) -> bool {
    matches!(
        path,
        "quality.marker_max_new"
            | "quality.developer_blocks"
            | "quality.hook_timeout_seconds"
            | "quality.hook_timeouts.mutate_request"
            | "quality.hook_timeouts.review_handback"
            | "quality.hook_timeouts.developer_gate"
            | "quality.hook_timeouts.commit_gate"
    )
}
