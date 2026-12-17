//! The home config a gate reads: config/home.json with the mode's local file laid over it (Python: config/homeconfig.py
//! `configMode`, `_local`, `_merge`). Mode DEV (the default, or config/mode absent) reads config/local.json when it
//! exists; mode TEST reads config/local.test.json and refuses a missing one. Dicts merge key by key, any other value
//! replaces the home value, and "_"-prefixed keys are comments. A broken, missing-in-TEST or non-object local file is
//! an error in both modes (fail closed).

use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};

use crate::home::HOME_CONFIG;

/// The config mode file, relative to the home root; no file means DEV.
const MODE_FILE: &str = "config/mode";

/// The mode the home runs in: "DEV" or "TEST" (config/mode, trimmed; no file is DEV).
///
/// # Errors
///
/// Returns an error when config/mode holds anything other than DEV or TEST, or when it exists but can't be read.
pub fn mode(home: &Path) -> Result<String, String> {
    let mode_path = home.join(MODE_FILE);
    match fs::read_to_string(&mode_path) {
        Ok(text) => match text.trim() {
            "DEV" | "TEST" => Ok(text.trim().to_owned()),
            other => Err(format!("{}: config mode {other:?} is invalid", mode_path.display())),
        },
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok("DEV".to_owned()),
        Err(e) => Err(format!("{}: can't read config mode ({e})", mode_path.display())),
    }
}

/// The mode's local file: the file path, or None when DEV has no local.json.
///
/// # Errors
///
/// Returns the error of [`mode`] when the mode can't be read, or an error in TEST mode when config/local.test.json is missing.
pub fn local_path(home: &Path) -> Result<Option<PathBuf>, String> {
    let (name, required) = match mode(home)?.as_str() {
        "TEST" => ("local.test.json", true),
        _ => ("local.json", false),
    };
    let path = home.join("config").join(name);
    if path.exists() {
        Ok(Some(path))
    } else if required {
        Err(format!("{}: missing; config mode TEST refuses fallback", path.display()))
    } else {
        Ok(None)
    }
}

/// The mode's local file parsed as a JSON object, or None when there is none.
///
/// # Errors
///
/// Returns the error of [`local_path`], the error of [`read_json`] when the file can't be read or parsed, or an error when it is valid JSON but not an object.
pub fn local(home: &Path) -> Result<Option<Value>, String> {
    let Some(path) = local_path(home)? else {
        return Ok(None);
    };
    let value = read_json(&path)?;
    if !value.is_object() {
        return Err(format!("{}: not a JSON object of sections", path.display()));
    }
    Ok(Some(value))
}

/// config/home.json with the mode's local file merged over it: the whole config a gate reads.
///
/// # Errors
///
/// Returns an error when config/home.json can't be read or parsed, or when the mode's local file fails (see [`local`]).
pub fn load(home: &Path) -> Result<Value, String> {
    let mut doc = read_json(&home.join(HOME_CONFIG))?;
    if let Some(over) = local(home)? {
        merge_over(&mut doc, &over);
    }
    Ok(doc)
}

/// One top-level section of `load(home)`, by name. A missing section is an error naming config/home.json.
///
/// # Errors
///
/// Returns the error of [`load`] when the config can't be loaded, or an error naming config/home.json when it has no section called `name`.
pub fn section(home: &Path, name: &str) -> Result<Value, String> {
    load(home)?
        .get(name)
        .cloned()
        .ok_or_else(|| format!("{} has no {name} section", home.join(HOME_CONFIG).display()))
}

/// Lays `src` over `dst`: dicts merge key by key, any other value replaces `dst`, and "_"-prefixed keys of `src` are
/// skipped (Python: homeconfig._merge).
pub fn merge_over(dst: &mut Value, src: &Value) {
    match (dst.as_object_mut(), src.as_object()) {
        (Some(d), Some(s)) => {
            for (key, value) in s.iter().filter(|(key, _)| !key.starts_with('_')) {
                match d.get_mut(key) {
                    Some(old) => merge_over(old, value),
                    None => {
                        d.insert(key.clone(), value.clone());
                    }
                }
            }
        }
        _ => *dst = src.clone(),
    }
}

/// Reads a JSON file; a read or parse failure names the file.
///
/// # Errors
///
/// Returns an error when the file can't be read or isn't valid JSON.
pub fn read_json(path: &Path) -> Result<Value, String> {
    let text = fs::read_to_string(path).map_err(|e| format!("{}: can't read ({e})", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: not valid JSON ({e})", path.display()))
}
