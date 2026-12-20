//! The packages a lockfile names, for the guarddog gate: `uv.lock` (pypi) and `package-lock.json` (npm). The ecosystem
//! comes from the file name. A malformed lockfile is an error, never an empty list.

use crate::toml_lite::{self, Value};
use serde_json::Value as Json;
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

/// One package a lockfile pins: its ecosystem, name and version. Ordered, so a set holds each once.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Package {
    pub ecosystem: &'static str,
    pub name: String,
    pub version: String,
    /// The SHA-256 of each wheel the lockfile lists for it (uv.lock only).
    pub wheels: Vec<String>,
    /// False when every way to it carries a marker for another platform, so it is never installed here (uv.lock only).
    pub installed_here: bool,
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
    let named = |e: String| format!("{}: {e}", path.display());
    if ecosystem == "pypi" {
        return uv_lock_registry(&text, sys_platform()).map_err(named);
    }
    Ok(npm_lock_packages(&text)
        .map_err(named)?
        .into_iter()
        .map(|(name, version)| Package { ecosystem, name, version, wheels: Vec::new(), installed_here: true })
        .collect())
}

/// Python's `sys.platform` for this machine; None when it is not one of the three known ones.
fn sys_platform() -> Option<&'static str> {
    match std::env::consts::OS {
        "linux" => Some("linux"),
        "macos" => Some("darwin"),
        "windows" => Some("win32"),
        _ => None,
    }
}

/// Whether a dependency marker can never hold on `platform`. Only the exact form `sys_platform == '<other>'` is read;
/// anything else may hold, so its package counts as installed.
fn marker_excludes(marker: &str, platform: &str) -> bool {
    marker
        .strip_prefix("sys_platform == '")
        .and_then(|rest| rest.strip_suffix('\''))
        .is_some_and(|other| !other.contains('\'') && other != platform)
}

/// The (name, marker) of every dependency a package entry lists: its own, and each optional or development group.
fn dependencies_of(entry: &toml_lite::Table) -> Vec<(&str, &str)> {
    let mut lists: Vec<&Value> = entry.get("dependencies").into_iter().collect();
    for group in ["optional-dependencies", "dev-dependencies"] {
        if let Some(Value::Table(groups)) = entry.get(group) {
            lists.extend(groups.values());
        }
    }
    let mut found = Vec::new();
    for list in lists {
        let Value::Array(items) = list else { continue };
        for item in items {
            if let Value::Table(item) = item {
                if let Some(name) = item.get("name").and_then(Value::as_str) {
                    found.push((name, item.get("marker").and_then(Value::as_str).unwrap_or("")));
                }
            }
        }
    }
    found
}

/// The names only reached through a dependency that another platform needs. A name nothing depends on, or one in a cycle
/// of its own, is not excluded.
fn other_platform_only(entries: &[&toml_lite::Table], platform: &str) -> BTreeSet<String> {
    let mut users: BTreeMap<&str, Vec<(&str, bool)>> = BTreeMap::new();
    for entry in entries {
        let user = entry.get("name").and_then(Value::as_str).unwrap_or("");
        for (name, marker) in dependencies_of(entry) {
            users.entry(name).or_default().push((user, marker_excludes(marker, platform)));
        }
    }
    let mut excluded = BTreeSet::new();
    loop {
        let before = excluded.len();
        for (name, uses) in &users {
            if uses.iter().all(|(user, never)| *never || excluded.contains(*user)) {
                excluded.insert((*name).to_string());
            }
        }
        if excluded.len() == before {
            return excluded;
        }
    }
}

/// The SHA-256 of each wheel an entry lists; a wheel without one is an error (it could not be matched to a file).
fn wheel_hashes(entry: &toml_lite::Table) -> Result<Vec<String>, String> {
    let Some(wheels) = entry.get("wheels") else {
        return Ok(Vec::new());
    };
    let Value::Array(wheels) = wheels else {
        return Err("a package's wheels is not an array".into());
    };
    wheels
        .iter()
        .map(|wheel| match wheel {
            Value::Table(wheel) => wheel
                .get("hash")
                .and_then(Value::as_str)
                .and_then(|hash| hash.strip_prefix("sha256:"))
                .map(str::to_string)
                .ok_or_else(|| "a wheel has no sha256 hash".to_string()),
            _ => Err("a wheel is not a table".to_string()),
        })
        .collect()
}

/// The registry packages of a uv.lock, with their wheels' hashes and whether they are installed on `platform` (None: all
/// count as installed). Package kinds are judged as in `uv_lock_packages`.
pub fn uv_lock_registry(text: &str, platform: Option<&str>) -> Result<Vec<Package>, String> {
    let root = toml_lite::parse(text).map_err(|e| format!("can't be read as TOML ({e})"))?;
    let entries = uv_entries(&root)?;
    let excluded = platform.map(|p| other_platform_only(&entries, p)).unwrap_or_default();
    let mut found = Vec::new();
    for entry in entries {
        if let Some((name, version)) = registry_package(entry)? {
            let wheels = wheel_hashes(entry).map_err(|e| format!("package {name}: {e}"))?;
            let installed_here = !excluded.contains(&name);
            found.push(Package { ecosystem: "pypi", name, version, wheels, installed_here });
        }
    }
    Ok(found)
}

/// (name, version) of every package a uv.lock takes from a registry; a project's own, git and path packages are not.
pub fn uv_lock_packages(text: &str) -> Result<Vec<(String, String)>, String> {
    Ok(uv_lock_registry(text, None)?.into_iter().map(|p| (p.name, p.version)).collect())
}

fn uv_entries(root: &toml_lite::Table) -> Result<Vec<&toml_lite::Table>, String> {
    match root.get("package") {
        None => Ok(Vec::new()),
        Some(Value::Array(items)) => items
            .iter()
            .map(|entry| match entry {
                Value::Table(entry) => Ok(entry),
                _ => Err("a package entry is not a table".to_string()),
            })
            .collect(),
        Some(_) => Err("package is not an array of tables".into()),
    }
}

/// (name, version) of an entry taken from a registry; None for a local project.
fn registry_package(entry: &toml_lite::Table) -> Result<Option<(String, String)>, String> {
    let Some(Value::Table(source)) = entry.get("source") else {
        return Err("a package has no source table".into());
    };
    let has = |kinds: &[&str]| kinds.iter().any(|kind| source.contains_key(*kind));
    let name = entry.get("name").and_then(Value::as_str);
    if !has(&["registry"]) {
        if has(&["git", "url"]) {
            // Code fetched from a remote place is code guarddog would have to scan, and it can't be read here.
            return Err(format!("package {} comes from a git or url source, which the gate can't scan", name.unwrap_or("?")));
        }
        if has(&["path", "directory", "editable", "virtual"]) {
            // A local project's code is in the tree, which gitleaks and semgrep scan.
            return Ok(None);
        }
        return Err("a package has a source kind the gate doesn't know".into());
    }
    match (name, entry.get("version").and_then(Value::as_str)) {
        (Some(name), Some(version)) => Ok(Some((name.to_string(), version.to_string()))),
        _ => Err("a registry package has no name or version".into()),
    }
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
