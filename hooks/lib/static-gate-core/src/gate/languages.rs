//! Language sections of the repo config and the unmeasured languages.

use super::*;

pub(crate) fn repo_languages(value: Option<&Value>) -> Result<(BTreeMap<String, Value>, BTreeSet<String>)> {
    let mut listed = BTreeMap::new();
    let mut off = BTreeSet::new();
    let Some(obj) = value.and_then(Value::as_object) else {
        return Ok((listed, off));
    };
    for (lang, entry) in obj {
        if entry == false {
            off.insert(lang.clone());
        } else if entry.is_object() {
            listed.insert(lang.clone(), entry.clone());
        } else {
            return Err(Error::Config(format!(
                "{CONFIG_FILE}: languages.{lang} must be an object or false"
            )));
        }
    }
    Ok((listed, off))
}

pub(crate) fn unmeasured_languages(
    order: &[String],
    repo: &Value,
    toolchains: Result<Value>,
    home: &Path,
) -> BTreeMap<String, String> {
    let mut reasons = BTreeMap::new();
    let toolchains = match toolchains {
        Ok(value) => Some(value),
        Err(error) => {
            for lang in order {
                reasons.insert(lang.clone(), error.to_string());
            }
            return reasons;
        }
    };
    for lang in order {
        let profile = toolchains
            .as_ref()
            .and_then(|v| v.pointer(&format!("/languages/{}", escape_pointer(lang))))
            .cloned()
            .unwrap_or_else(|| json!({}));
        let repo_entry = repo
            .pointer(&format!("/languages/{}", escape_pointer(lang)))
            .filter(|v| v.is_object())
            .cloned()
            .unwrap_or_else(|| json!({}));
        let mut merged = profile
            .as_object()
            .map(|map| {
                Value::Object(
                    map.iter()
                        .filter(|(key, _)| !key.starts_with('_'))
                        .map(|(key, value)| (key.clone(), value.clone()))
                        .collect(),
                )
            })
            .unwrap_or_else(|| json!({}));
        if let (Some(target), Some(overrides)) = (merged.as_object_mut(), repo_entry.as_object()) {
            for (key, value) in overrides {
                target.insert(key.clone(), value.clone());
            }
        }
        let missing: Vec<&str> = ["coverage", "test"]
            .into_iter()
            .filter(|key| !merged.get(key).is_some_and(nonempty))
            .collect();
        let reason = if !missing.is_empty() {
            let keys = missing.join(" or ");
            Some(format!("no {keys} command for {lang}: neither the home toolchain profile {} section 'toolchains' nor languages.{lang} in {CONFIG_FILE} gives one", home.join(HOME_CONFIG).display()))
        } else {
            let tools = toolchains
                .as_ref()
                .and_then(|v| v.get("tools"))
                .cloned()
                .unwrap_or_else(|| json!({}));
            let repo_keys: BTreeSet<String> = repo_entry
                .as_object()
                .map(|o| o.keys().cloned().collect())
                .unwrap_or_default();
            command_resolution_problem(lang, &merged, &repo_keys, &tools, home)
        };
        if let Some(reason) = reason {
            reasons.insert(lang.clone(), reason);
        }
    }
    reasons
}

pub(crate) fn escape_pointer(text: &str) -> String {
    text.replace('~', "~0").replace('/', "~1")
}
pub(crate) fn nonempty(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        _ => true,
    }
}
