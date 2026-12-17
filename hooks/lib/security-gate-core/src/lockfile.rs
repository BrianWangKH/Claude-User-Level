//! The packages a lockfile names, for the guarddog gate: `uv.lock` (pypi) and `package-lock.json` (npm). The ecosystem
//! comes from the file name. A malformed lockfile is an error, never an empty list.

use crate::toml_lite::{self, Value};
use serde_json::Value as Json;
use std::fs;
use std::path::Path;

/// One package a lockfile pins: its ecosystem, name and version. Ordered, so a set holds each once.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Package {
    pub ecosystem: &'static str,
    pub name: String,
    pub version: String,
}

/// The ecosystem of a lockfile by its file name; any other name is an error.
pub fn ecosystem_of(path: &Path) -> Result<&'static str, String> {
    match path.file_name().and_then(|n| n.to_str()) {
        Some("uv.lock") => Ok("pypi"),
        Some("package-lock.json") => Ok("npm"),
        _ => Err(format!(
            "{} is not a lockfile guarddog reads (uv.lock or package-lock.json)",
            path.display()
        )),
    }
}

/// The packages one lockfile names, read from its file.
pub fn read_packages(path: &Path) -> Result<Vec<Package>, String> {
    let ecosystem = ecosystem_of(path)?;
    let text = fs::read_to_string(path).map_err(|e| format!("{} can't be read ({e})", path.display()))?;
    let pairs = if ecosystem == "pypi" { uv_lock_packages(&text) } else { npm_lock_packages(&text) }
        .map_err(|e| format!("{}: {e}", path.display()))?;
    Ok(pairs
        .into_iter()
        .map(|(name, version)| Package { ecosystem, name, version })
        .collect())
}

/// (name, version) of every package a uv.lock takes from a registry; a project's own, git and path packages are not.
pub fn uv_lock_packages(text: &str) -> Result<Vec<(String, String)>, String> {
    let root = toml_lite::parse(text).map_err(|e| format!("can't be read as TOML ({e})"))?;
    let entries = match root.get("package") {
        None => return Ok(Vec::new()),
        Some(Value::Array(items)) => items,
        Some(_) => return Err("package is not an array of tables".into()),
    };
    let mut found = Vec::new();
    for entry in entries {
        let Value::Table(entry) = entry else {
            return Err("a package entry is not a table".into());
        };
        let source = match entry.get("source") {
            Some(Value::Table(source)) => source,
            _ => return Err("a package has no source table".into()),
        };
        if source.contains_key("registry") {
            // scanned below
        } else if ["git", "url"].iter().any(|kind| source.contains_key(*kind)) {
            // Code fetched from a remote place is code guarddog would have to scan, and it can't be read here.
            let name = entry.get("name").and_then(Value::as_str).unwrap_or("?");
            return Err(format!("package {name} comes from a git or url source, which the gate can't scan"));
        } else if ["path", "directory", "editable", "virtual"].iter().any(|kind| source.contains_key(*kind)) {
            // A local project's code is in the tree, which gitleaks and semgrep scan.
            continue;
        } else {
            return Err("a package has a source kind the gate doesn't know".into());
        }
        let name = entry.get("name").and_then(Value::as_str);
        let version = entry.get("version").and_then(Value::as_str);
        match (name, version) {
            (Some(name), Some(version)) => found.push((name.to_string(), version.to_string())),
            _ => return Err("a registry package has no name or version".into()),
        }
    }
    Ok(found)
}

/// (name, version) of every package a package-lock.json lists under node_modules/ (links, such as workspaces, are not).
pub fn npm_lock_packages(text: &str) -> Result<Vec<(String, String)>, String> {
    let data: Json = serde_json::from_str(text).map_err(|e| format!("not valid JSON ({e})"))?;
    let packages = data
        .get("packages")
        .and_then(Json::as_object)
        .ok_or("has no packages section (lockfileVersion 2 or 3 is needed)")?;
    let mut found = Vec::new();
    for (key, entry) in packages {
        let Some((_, name)) = key.rsplit_once("node_modules/") else {
            continue;
        };
        let Some(entry) = entry.as_object() else {
            return Err(format!("{key} is not an object"));
        };
        if entry.get("link") == Some(&Json::Bool(true)) {
            continue;
        }
        let version = entry
            .get("version")
            .and_then(Json::as_str)
            .ok_or_else(|| format!("{key} has no version"))?;
        found.push((name.to_string(), version.to_string()));
    }
    Ok(found)
}
