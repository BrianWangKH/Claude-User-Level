//! Filesystem discovery and read semantics for the config inventory CLI.
//!
//! This module deliberately does not parse source files or interpret inventory policy. It
//! exposes the ordered paths and text that the CLI hands to those adapters.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};

pub const SCAN_DIRS: &[&str] = &[
    "hooks",
    "config",
    "skills",
    "agents",
    "mods",
    "templates",
    "scripts",
];
pub const REF_ONLY_FILES: &[&str] = &["README.md", "CLAUDE.md", "ARCHITECTURE.md"];
pub const PERSONAL_SETTINGS: &[&str] = &["local.json", "local.test.json"];
pub const SKIP_PARTS: &[&str] = &["__pycache__", ".trash", "node_modules", "types", ".git"];
pub const SOURCE_IGNORE_FILE: &str = "gitignore";
pub const INSTALLED_IGNORE_FILE: &str = ".gitignore";
pub const SELF: &str = "hooks/tools/config-inventory.py";
pub const SNAPSHOT: &str = "hooks/tests/config-inventory.snapshot.json";
pub const SETTINGS_FILES: &[&str] = &["settings.json"];

/// Paths discovered from a tree, kept relative and slash-normalized for stable reports.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TreeFacts {
    pub scanned_files: Vec<String>,
    pub ref_only_files: Vec<String>,
    pub settings_files: Vec<String>,
    pub template_files: Vec<String>,
    pub home_modules: Vec<String>,
}

/// A rooted view over the input tree. Metadata calls follow symlinks, matching pathlib.
#[derive(Clone, Debug)]
pub struct Tree {
    root: PathBuf,
}

impl Tree {
    pub fn new(root: impl AsRef<Path>) -> io::Result<Self> {
        Ok(Self {
            root: resolve_like_pathlib(root.as_ref())?,
        })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn exists(&self, rel: impl AsRef<Path>) -> bool {
        self.root.join(rel).exists()
    }
    pub fn is_file(&self, rel: impl AsRef<Path>) -> bool {
        self.root.join(rel).is_file()
    }
    pub fn is_dir(&self, rel: impl AsRef<Path>) -> bool {
        self.root.join(rel).is_dir()
    }

    /// Python `Path.read_text(encoding="utf-8")` semantics: invalid UTF-8 is an error and
    /// universal newlines convert CRLF and bare CR to LF.
    pub fn read_text(&self, rel: impl AsRef<Path>) -> io::Result<String> {
        let raw = fs::read(self.root.join(rel))?;
        let text =
            String::from_utf8(raw).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        Ok(text.replace("\r\n", "\n").replace('\r', "\n"))
    }

    /// Choose the source-tree ignore template when it is a file, otherwise the installed name.
    /// Unreadable or non-UTF-8 ignore files act as an empty rule list, like the Python adapter.
    pub fn ignore_text(&self, directory: impl AsRef<Path>) -> Option<String> {
        let dir = directory.as_ref();
        let source = dir.join(SOURCE_IGNORE_FILE);
        let installed = dir.join(INSTALLED_IGNORE_FILE);
        let selected = if self.is_file(&source) {
            source
        } else {
            installed
        };
        self.read_text(selected).ok()
    }

    /// Read the scanned homepath module as data. Missing means no search directories; an
    /// unreadable or invalid UTF-8 file is returned as an error for the CLI to report.
    pub fn homepath_source(&self) -> io::Result<Option<String>> {
        let path = Path::new("hooks/lib/homepath.py");
        if !self.is_file(path) {
            return Ok(None);
        }
        self.read_text(path).map(Some)
    }

    pub fn discover(&self) -> io::Result<TreeFacts> {
        let mut facts = TreeFacts::default();
        for top in SCAN_DIRS {
            let base = self.root.join(top);
            if !base.is_dir() {
                continue;
            }
            let mut paths = Vec::new();
            walk_files(&base, &mut paths);
            paths.sort();
            for path in paths {
                let rel = path
                    .strip_prefix(&self.root)
                    .expect("walk remains under root");
                if rel
                    .components()
                    .any(|c| SKIP_PARTS.iter().any(|part| c.as_os_str() == *part))
                    || rel == Path::new(SELF)
                    || rel == Path::new(SNAPSHOT)
                {
                    continue;
                }
                facts.scanned_files.push(display_path(rel));
            }
        }
        for name in REF_ONLY_FILES {
            if self.is_file(name) {
                facts.ref_only_files.push((*name).to_owned());
            }
        }
        facts.settings_files = self.settings_files();
        facts.template_files = self.glob_json("templates", None);
        facts.home_modules = self.home_module_names();
        Ok(facts)
    }

    /// Python glob ordering and selection for home JSON settings, excluding personal overrides.
    pub fn settings_files(&self) -> Vec<String> {
        let mut found = self.glob_json("config", Some(PERSONAL_SETTINGS));
        found.extend(self.glob_json("config/registry", None));
        found.extend(self.glob_json("hooks", None));
        let mut hook_children = self.glob_child_json("hooks");
        hook_children.retain(|p| {
            Path::new(p).parent().and_then(Path::file_name) != Some(std::ffi::OsStr::new("tests"))
        });
        found.extend(hook_children);
        found.extend(self.glob_pattern_dir_json("mods", "config.json"));
        found
    }

    fn glob_json(&self, dir: &str, exclude: Option<&[&str]>) -> Vec<String> {
        let mut out = Vec::new();
        let Ok(iter) = fs::read_dir(self.root.join(dir)) else {
            return out;
        };
        for entry in iter.flatten() {
            let path = entry.path();
            // pathlib.glob yields matching directories and dangling symlinks too. Callers use
            // the path name for settings scope even when later reads cannot open it.
            if has_suffix(&path, ".json") {
                let name = path.file_name().unwrap_or_default();
                if exclude.is_some_and(|xs| xs.iter().any(|x| name == *x)) {
                    continue;
                }
                out.push(display_path(path.strip_prefix(&self.root).unwrap()));
            }
        }
        out.sort();
        out
    }

    fn glob_child_json(&self, dir: &str) -> Vec<String> {
        let mut out = Vec::new();
        let Ok(children) = fs::read_dir(self.root.join(dir)) else {
            return out;
        };
        for child in children.flatten() {
            if !child.path().is_dir() {
                continue;
            }
            let Ok(files) = fs::read_dir(child.path()) else {
                continue;
            };
            for file in files.flatten() {
                let p = file.path();
                if has_suffix(&p, ".json") {
                    out.push(display_path(p.strip_prefix(&self.root).unwrap()));
                }
            }
        }
        out.sort();
        out
    }

    fn glob_pattern_dir_json(&self, dir: &str, filename: &str) -> Vec<String> {
        let mut out = Vec::new();
        let Ok(children) = fs::read_dir(self.root.join(dir)) else {
            return out;
        };
        for child in children.flatten() {
            let p = child.path().join(filename);
            // Include files, directories, and dangling symlinks, as pathlib.glob does, but
            // don't invent a match when the final path component is absent.
            if fs::symlink_metadata(&p).is_ok() {
                out.push(display_path(p.strip_prefix(&self.root).unwrap()));
            }
        }
        out.sort();
        out
    }

    fn home_module_names(&self) -> Vec<String> {
        let mut names = Vec::new();
        for dir in ["hooks", "config"] {
            let base = self.root.join(dir);
            let Ok(entries) = fs::read_dir(&base) else {
                continue;
            };
            for entry in entries.flatten() {
                let p = entry.path();
                if has_suffix(&p, ".py") {
                    if let Some(s) = p.file_stem().and_then(|x| x.to_str()) {
                        names.push(s.to_owned());
                    }
                } else if p.is_dir() && dir == "hooks" {
                    if p.file_name().is_some_and(|n| n == "tests") {
                        continue;
                    }
                    if let Ok(files) = fs::read_dir(p) {
                        for f in files.flatten() {
                            let fp = f.path();
                            if has_suffix(&fp, ".py") {
                                if let Some(s) = fp.file_stem().and_then(|x| x.to_str()) {
                                    names.push(s.to_owned());
                                }
                            }
                        }
                    }
                }
            }
        }
        names.sort();
        names.dedup();
        names
    }
}

fn walk_files(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        let Ok(ty) = entry.file_type() else { continue };
        // pathlib.rglob does not descend through a symlinked directory. It does yield a symlink
        // to a file because Path.is_file() follows that link.
        if ty.is_dir() {
            walk_files(&path, out);
        } else if path.is_file() {
            out.push(path);
        }
    }
}

fn resolve_like_pathlib(path: &Path) -> io::Result<PathBuf> {
    let absolute = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()?.join(path)
    };
    let mut normalized = PathBuf::new();
    for component in absolute.components() {
        match component {
            std::path::Component::CurDir => {}
            std::path::Component::ParentDir => {
                if normalized.parent().is_some() {
                    normalized.pop();
                }
            }
            other => normalized.push(other.as_os_str()),
        }
    }
    if let Ok(real) = fs::canonicalize(&normalized) {
        return Ok(real);
    }
    let mut ancestor = normalized.as_path();
    let mut missing = Vec::new();
    loop {
        match fs::canonicalize(ancestor) {
            Ok(real) => {
                let mut out = real;
                for part in missing.into_iter().rev() {
                    out.push(part);
                }
                return Ok(out);
            }
            Err(error) if ancestor.parent().is_some() => {
                if let Some(name) = ancestor.file_name() {
                    missing.push(name.to_os_string());
                }
                ancestor = ancestor.parent().unwrap();
                if !ancestor.as_os_str().is_empty() {
                    continue;
                }
                return Err(error);
            }
            Err(error) => return Err(error),
        }
    }
}

fn display_path(path: &Path) -> String {
    path.components()
        .map(|c| c.as_os_str().to_string_lossy())
        .collect::<Vec<_>>()
        .join("/")
}

fn has_suffix(path: &Path, suffix: &str) -> bool {
    path.file_name()
        .is_some_and(|name| name.to_string_lossy().ends_with(suffix))
}
