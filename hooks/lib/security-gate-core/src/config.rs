//! The `security_gate` section of `config/home.json` (merged with `config/local.json` by the CLI).
//! Every value is read from config; the parser rejects missing, unknown or malformed values, and
//! checks what it can at load (exit-code lists, time arithmetic) so a bad config is never run.

use crate::sandbox::{settings_from_section, Isolation};
use gate_runner_core::config_values;
use gate_runner_core::sandbox::bwrap_problem;
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Schema names (the keys the config must have). Values are all in config.
/// `git` runs plumbing only (rev-list, diff-tree, cat-file) to materialise a commit range; never a checkout or index.
pub const TOOLS: [&str; 6] = ["gitleaks", "semgrep", "osv_scanner", "cargo_audit", "guarddog", "git"];
pub const STORES: [&str; 3] = ["osv_db", "advisory_db", "guarddog_lists"];
pub const FRESHNESS: [&str; 3] = ["guarddog_lists", "osv_db", "advisory_db"];
pub const GATES: [&str; 5] = ["gitleaks", "semgrep", "osv", "cargo-audit", "guarddog"];
/// The reasons a scan is skipped (keys of `skip_messages`): an engine, the rules or a database is not installed.
pub const SKIP_KINDS: [&str; 3] = ["engine", "rules", "database"];
const REQUIRED: [&str; 18] = [
    "skipped_exit_codes",
    "skip_messages",
    "skip_checks",
    "tools",
    "stores",
    "semgrep_rule_paths",
    "guarddog_list_files",
    "guarddog_stderr_block_patterns",
    "guarddog_recorded_rule_prefixes",
    "guarddog_approved_wheels",
    "freshness_hours",
    "env_allowlist",
    "spawn_busy_retries_count",
    "exit_codes",
    "gitleaks_config",
    "materialise_max_count",
    "materialise_max_bytes",
    "scan_lockfiles",
];
const SECONDS_PER_HOUR: u64 = 3600;

pub use gate_runner_core::ExitCodes;

#[derive(Clone, Debug)]
pub struct Config {
    /// The Claude home root that home-relative path settings resolve against.
    home: PathBuf,
    tools: BTreeMap<String, String>,
    stores: BTreeMap<String, String>,
    /// Per store (and guarddog_lists), the limit in seconds; None when freshness_hours leaves it empty (no limit).
    freshness: BTreeMap<String, Option<Duration>>,
    exit_codes: BTreeMap<String, ExitCodes>,
    semgrep_rule_paths: Vec<String>,
    guarddog_list_files: BTreeMap<String, String>,
    stderr_block_patterns: Vec<String>,
    recorded_rule_prefixes: Vec<String>,
    /// Per approved wheel (its SHA-256), the rules a person accepted for that very file.
    approved_wheels: BTreeMap<String, Vec<String>>,
    /// `driver.driver_wheels`, the directory the wheels are installed from (one value for the whole home).
    wheels: Option<String>,
    env_allowlist: Vec<String>,
    spawn_busy_retries_count: u32,
    gitleaks_config: String,
    materialise_max_count: u64,
    materialise_max_bytes: u64,
    osv_lockfile_names: Vec<String>,
    cargo_audit_lockfile_names: Vec<String>,
    guarddog_lockfile_names: BTreeMap<String, Vec<String>>,
    isolation: Isolation,
    /// The exit code of a skipped scan (`skipped_exit_codes`): not 0, 1 or 2, and no gate's pass or block code.
    skipped_exit_code: i32,
    /// The warning text per skip reason (`skip_messages`), with `{gate}`, `{item}` and `{checks}` placeholders.
    skip_messages: BTreeMap<String, String>,
    /// What each gate checks, the `{checks}` of its warnings (`skip_checks`).
    skip_checks: BTreeMap<String, String>,
}

impl Config {
    /// The CLI's config: the security_gate section and the gate_sandbox section, so every scanner runs in the sandbox.
    pub fn from_sections(section: &Value, gate_sandbox: &Value, home: &Path) -> Result<Config, String> {
        let mut config = Config::from_section(section, home)?;
        config.isolation = Isolation::Sandboxed(settings_from_section(gate_sandbox)?);
        Ok(config)
    }

    /// The security_gate section alone: the scanners run unsandboxed (Isolation::Unsandboxed). Library callers and the
    /// unit tests use this, with a fake runner in the Context; the CLI never does (from_sections).
    /// `home` is the Claude home root: the base of every home-relative path setting (`gitleaks_config`).
    pub fn from_section(section: &Value, home: &Path) -> Result<Config, String> {
        let map = object(section, "security_gate")?;
        let unknown: Vec<&String> = map
            .keys()
            .filter(|k| !k.starts_with('_') && !REQUIRED.contains(&k.as_str()))
            .collect();
        if !unknown.is_empty() {
            return Err(format!("security_gate has unknown key(s) {unknown:?}"));
        }
        for key in REQUIRED {
            if !map.contains_key(key) {
                return Err(format!("security_gate.{key} is missing"));
            }
        }
        let tools = names(&map["tools"], &TOOLS, "security_gate.tools")?;
        let stores = names(&map["stores"], &STORES, "security_gate.stores")?;
        let list_files = list_files(&map["guarddog_list_files"])?;
        let hours = names(&map["freshness_hours"], &FRESHNESS, "security_gate.freshness_hours")?;
        let mut freshness = BTreeMap::new();
        for name in FRESHNESS {
            // An empty value is no limit (the home default); anything else must be a positive whole number of hours.
            let raw = hours.get(name).map(|s| s.as_str()).unwrap_or("");
            let limit = if raw.is_empty() {
                None
            } else {
                let h = positive(Some(raw), &format!("security_gate.freshness_hours.{name}"))?;
                let secs = h
                    .checked_mul(SECONDS_PER_HOUR)
                    .ok_or_else(|| format!("security_gate.freshness_hours.{name} overflows seconds"))?;
                Some(Duration::from_secs(secs))
            };
            freshness.insert(name.to_string(), limit);
        }
        let exit_codes = exit_codes(&map["exit_codes"])?;
        let skipped_exit_code = skipped_code(&map["skipped_exit_codes"], &exit_codes)?;
        let skip_messages = names(&map["skip_messages"], &SKIP_KINDS, "security_gate.skip_messages")?;
        let skip_checks = names(&map["skip_checks"], &GATES, "security_gate.skip_checks")?;
        let rules = config_values::strings(map, "security_gate.semgrep_rule_paths")?;
        let patterns = config_values::strings(map, "security_gate.guarddog_stderr_block_patterns")?;
        if patterns.iter().any(String::is_empty) {
            return Err("security_gate.guarddog_stderr_block_patterns has an empty pattern".into());
        }
        let recorded = config_values::strings(map, "security_gate.guarddog_recorded_rule_prefixes")?;
        if recorded.iter().any(String::is_empty) {
            return Err("security_gate.guarddog_recorded_rule_prefixes has an empty prefix, which would match every rule".into());
        }
        let approved_wheels = approved_wheels(&map["guarddog_approved_wheels"])?;
        let env_allowlist = env_names(map)?;
        // Checked against u32::MAX by the shared reader, so the narrowing cannot truncate.
        let retries = config_values::whole(map, "security_gate.spawn_busy_retries_count", 0, Some(u64::from(u32::MAX)))?
            as u32;
        let gitleaks_config = config_values::text(map, "security_gate.gitleaks_config")?.to_string();
        let materialise_max_count = config_values::whole(map, "security_gate.materialise_max_count", 1, None)?;
        let materialise_max_bytes = config_values::whole(map, "security_gate.materialise_max_bytes", 1, None)?;
        let (osv_lockfile_names, cargo_audit_lockfile_names, guarddog_lockfile_names) =
            scan_lockfiles(&map["scan_lockfiles"], &list_files)?;
        Ok(Config {
            osv_lockfile_names,
            cargo_audit_lockfile_names,
            guarddog_lockfile_names,
            home: home.to_path_buf(),
            tools,
            stores,
            freshness,
            exit_codes,
            semgrep_rule_paths: rules,
            guarddog_list_files: list_files,
            stderr_block_patterns: patterns,
            recorded_rule_prefixes: recorded,
            approved_wheels,
            wheels: None,
            env_allowlist,
            spawn_busy_retries_count: retries,
            gitleaks_config,
            materialise_max_count,
            materialise_max_bytes,
            isolation: Isolation::Unsandboxed,
            skipped_exit_code,
            skip_messages,
            skip_checks,
        })
    }

    /// This config with the directory of the installed wheels (`driver.driver_wheels`).
    #[must_use]
    pub fn with_wheels(mut self, configured: Option<String>) -> Config {
        self.wheels = configured.filter(|raw| !raw.is_empty());
        self
    }

    /// The directory of the installed wheels; not configured, or not a directory, is an error.
    ///
    /// # Errors
    ///
    /// `driver.driver_wheels` is not set, broken, or names no directory.
    pub fn wheels(&self) -> Result<PathBuf, String> {
        let what = "driver.driver_wheels";
        let raw = self.wheels.as_deref().ok_or_else(|| format!("{what} is not set, so no installed wheel can be scanned"))?;
        let path = self.resolve_path(raw, what)?;
        if path.is_dir() {
            Ok(path)
        } else {
            Err(format!("{what} {} is not a directory", path.display()))
        }
    }

    /// Whether a guarddog rule only names an ability (read a file, open a connection): recorded, never a block.
    pub fn is_recorded_rule(&self, rule: &str) -> bool {
        self.recorded_rule_prefixes.iter().any(|prefix| rule.starts_with(prefix.as_str()))
    }

    /// Whether a person accepted `rule` for the wheel with this SHA-256.
    pub fn is_approved(&self, sha256: &str, rule: &str) -> bool {
        self.approved_wheels.get(sha256).is_some_and(|rules| rules.iter().any(|accepted| accepted == rule))
    }

    /// How the scanners run (Sandboxed from the CLI's from_sections).
    pub fn isolation(&self) -> &Isolation {
        &self.isolation
    }

    /// The file names osv-scanner reads (scan_lockfiles.osv).
    pub fn osv_lockfile_names(&self) -> &[String] {
        &self.osv_lockfile_names
    }

    /// The file names cargo-audit reads (scan_lockfiles.cargo_audit).
    pub fn cargo_audit_lockfile_names(&self) -> &[String] {
        &self.cargo_audit_lockfile_names
    }

    /// Per guarddog ecosystem, the lockfile names whose registry packages guarddog checks (scan_lockfiles.guarddog).
    pub fn guarddog_lockfile_names(&self) -> &BTreeMap<String, Vec<String>> {
        &self.guarddog_lockfile_names
    }

    /// The most files a gate may copy into its scan directory (gitleaks modes); more is an error, never a cut-off.
    pub fn materialise_max_count(&self) -> u64 {
        self.materialise_max_count
    }

    /// The most bytes a gate may copy into its scan directory (gitleaks modes); more is an error, never a cut-off.
    pub fn materialise_max_bytes(&self) -> u64 {
        self.materialise_max_bytes
    }

    /// The gitleaks rules file passed to every gitleaks run. A relative value is taken from the home root, an absolute
    /// one as it is; empty, a `..` component or a missing file is an error.
    pub fn gitleaks_config(&self) -> Result<PathBuf, String> {
        gate_runner_core::home::file(&self.home, &self.gitleaks_config, "security_gate.gitleaks_config")
    }
    /// The tool's executable path. A value with no `/` is a command name looked up on PATH, as the other gates run git;
    /// any other value resolves like `gitleaks_config` (relative to the home root, absolute as it is). Empty, a `..`
    /// component, a missing or a non-executable file is an error, and names the path.
    pub fn tool(&self, name: &str) -> Result<PathBuf, String> {
        let raw = self
            .tools
            .get(name)
            .ok_or_else(|| format!("no tool {name} in security_gate.tools"))?;
        if raw.is_empty() {
            return Err(format!("tool path for {name} is empty in security_gate.tools"));
        }
        let path = if raw.contains('/') {
            self.resolve_path(raw, &format!("security_gate.tools.{name}"))?
        } else {
            on_path(raw).ok_or_else(|| format!("tool {name}: command {raw} is not on PATH"))?
        };
        let meta = std::fs::metadata(&path)
            .map_err(|e| format!("tool {name} at {} can't be read ({e})", path.display()))?;
        if !meta.is_file() || meta.permissions().mode() & 0o111 == 0 {
            return Err(format!("tool {name} at {} is not an executable file", path.display()));
        }
        Ok(path)
    }

    /// The offline store's directory: relative to the home root, or absolute as it is; empty or a `..` is an error.
    pub fn store(&self, name: &str) -> Result<PathBuf, String> {
        let raw = self
            .stores
            .get(name)
            .ok_or_else(|| format!("no store {name} in security_gate.stores"))?;
        if raw.is_empty() {
            return Err(format!("store path for {name} is empty in security_gate.stores"));
        }
        self.resolve_path(raw, &format!("security_gate.stores.{name}"))
    }

    /// A path setting resolved as the gate's settings are: `~/...` against the user's HOME (which must be set to an
    /// absolute path), `/...` as it is (a system tool), any other relative value against the tree root. A `..`
    /// component is refused in every form.
    fn resolve_path(&self, raw: &str, what: &str) -> Result<PathBuf, String> {
        self.located(raw, what)?
            .ok_or_else(|| format!("{what} {raw} matches no path"))
    }

    /// `resolve_path`, but None when nothing is there to resolve to: a `*` that matches no entry (the directory it
    /// lists may be missing too). The other errors are the same as `resolve_path`'s.
    fn located(&self, raw: &str, what: &str) -> Result<Option<PathBuf>, String> {
        if let Some(rest) = raw.strip_prefix("~/") {
            if rest.split('/').any(|part| part == "..") {
                return Err(format!("{what} {raw} has a .. component"));
            }
            let home = std::env::var_os("HOME")
                .map(PathBuf::from)
                .filter(|path| path.is_absolute())
                .ok_or_else(|| format!("{what} {raw} is under ~, but HOME is unset or not an absolute path"))?;
            return expand_glob(home.join(rest), raw, what);
        }
        let path = gate_runner_core::home::resolve(&self.home, raw, what)?;
        expand_glob(path, raw, what)
    }

    /// Whether the path setting `raw` names nothing installed: it is empty, or nothing is at the path (a `*` matching no
    /// entry counts as nothing). A path that is there is installed even when it is broken: the use of it (`tool`,
    /// `store`, the rules) then gives the error.
    fn absent_path(&self, raw: &str, what: &str) -> Result<bool, String> {
        if raw.is_empty() {
            return Ok(true);
        }
        let Some(path) = self.located(raw, what)? else {
            return Ok(true);
        };
        match std::fs::symlink_metadata(&path) {
            Ok(_) => Ok(false),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(true),
            Err(e) => Err(format!("{what} {raw} can't be read ({e})")),
        }
    }

    /// Whether the tool `name` is not installed, for the skip rule: its path is empty or names nothing, or (a bare
    /// command name) no file of that name is on PATH. `git` is plumbing the gates cannot do without, so it is never a
    /// skip: its absence is an error where it is run.
    ///
    /// # Errors
    ///
    /// The name is not in `security_gate.tools`, or the path is a broken setting (a `..`, an unreadable path).
    pub fn tool_absent(&self, name: &str) -> Result<bool, String> {
        let raw = self
            .tools
            .get(name)
            .ok_or_else(|| format!("no tool {name} in security_gate.tools"))?;
        if name == crate::sandbox::GIT {
            return Ok(false);
        }
        if !raw.is_empty() && !raw.contains('/') {
            return Ok(on_path(raw).is_none());
        }
        self.absent_path(raw, &format!("security_gate.tools.{name}"))
    }

    /// Whether the offline store `name` is not installed: its path is empty or names nothing.
    ///
    /// # Errors
    ///
    /// The name is not in `security_gate.stores`, or the path is a broken setting.
    pub fn store_absent(&self, name: &str) -> Result<bool, String> {
        let raw = self
            .stores
            .get(name)
            .ok_or_else(|| format!("no store {name} in security_gate.stores"))?;
        self.absent_path(raw, &format!("security_gate.stores.{name}"))
    }

    /// Whether the gitleaks rules file is not installed: the setting is empty, or no file is at its path.
    ///
    /// # Errors
    ///
    /// The setting has a `..` component (the home path check of `gitleaks_config`).
    pub fn gitleaks_config_absent(&self) -> Result<bool, String> {
        let what = "security_gate.gitleaks_config";
        if self.gitleaks_config.is_empty() {
            return Ok(true);
        }
        let path = gate_runner_core::home::resolve(&self.home, &self.gitleaks_config, what)?;
        match std::fs::symlink_metadata(&path) {
            Ok(_) => Ok(false),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(true),
            Err(e) => Err(format!("{what} {} can't be read ({e})", path.display())),
        }
    }

    /// The semgrep rule paths that are not installed (empty, or nothing at the path), as the config has them. The
    /// list itself must not be empty and the entries that are there must be usable: those are errors.
    ///
    /// # Errors
    ///
    /// The list is empty, or a rule path that is there is broken (see `semgrep_rule_problems`).
    pub fn semgrep_rules_absent(&self) -> Result<Vec<String>, String> {
        if self.semgrep_rule_paths.is_empty() {
            return Err("security_gate.semgrep_rule_paths must be a non-empty list".into());
        }
        let problems = self.semgrep_rule_problems();
        if !problems.is_empty() {
            return Err(problems.join("; "));
        }
        let mut absent = Vec::new();
        for rule in &self.semgrep_rule_paths {
            if self.absent_path(rule, "security_gate.semgrep_rule_paths entry")? {
                absent.push(rule.clone());
            }
        }
        Ok(absent)
    }

    /// The setting of a tool as a warning names it: its key and its path.
    pub fn tool_setting(&self, name: &str) -> String {
        format!("security_gate.tools.{name} {:?}", self.tools.get(name).map_or("", String::as_str))
    }

    /// The setting of a store as a warning names it: its key and its path.
    pub fn store_setting(&self, name: &str) -> String {
        format!("security_gate.stores.{name} {:?}", self.stores.get(name).map_or("", String::as_str))
    }

    /// The setting of one semgrep rule path as a warning names it.
    pub fn rule_setting(&self, rule: &str) -> String {
        format!("security_gate.semgrep_rule_paths entry {rule:?}")
    }

    /// The setting of the gitleaks rules file as a warning names it.
    pub fn gitleaks_config_setting(&self) -> String {
        format!("security_gate.gitleaks_config {:?}", self.gitleaks_config)
    }

    /// The exit code of a skipped run (`security_gate.skipped_exit_codes`, one code).
    pub fn skipped_exit_code(&self) -> i32 {
        self.skipped_exit_code
    }

    /// The warning of a skipped scan: the `kind` template of `skip_messages` with `{gate}` (the gate's name), `{item}`
    /// (the setting or path that is not installed) and `{checks}` (the gate's `skip_checks` entry) filled in.
    pub fn skip_warning(&self, kind: &str, gate: &str, item: &str) -> String {
        let template = self.skip_messages.get(kind).map_or("", String::as_str);
        let checks = self.skip_checks.get(gate).map_or("", String::as_str);
        template.replace("{gate}", gate).replace("{item}", item).replace("{checks}", checks)
    }

    /// The age limit of a store (or guarddog_lists): None when freshness_hours leaves it empty (no limit).
    pub fn freshness(&self, name: &str) -> Result<Option<Duration>, String> {
        self.freshness
            .get(name)
            .copied()
            .ok_or_else(|| format!("no freshness limit {name}"))
    }

    pub fn exit_codes(&self, gate: &str) -> ExitCodes {
        self.exit_codes
            .get(gate)
            .cloned()
            .unwrap_or(ExitCodes { pass: vec![], block: vec![] })
    }

    pub fn semgrep_rule_paths(&self) -> &[String] {
        &self.semgrep_rule_paths
    }

    /// The semgrep rule paths as passed to semgrep: each resolved like the tool paths (home-relative or absolute), and
    /// each must exist. An empty list is an error (semgrep has no rules to run).
    pub fn semgrep_rules(&self) -> Result<Vec<String>, String> {
        let problems = self.semgrep_rule_problems();
        if !problems.is_empty() {
            return Err(problems.join("; "));
        }
        self.semgrep_rule_paths
            .iter()
            .map(|rule| {
                let path = self.resolve_path(rule, "security_gate.semgrep_rule_paths entry")?;
                Ok(path.display().to_string())
            })
            .collect()
    }

    /// One problem per semgrep rule path that is broken (every entry is checked, none is skipped), or the empty list
    /// problem. A rule path that is not installed (nothing at it) is no problem: semgrep is skipped for it, see
    /// `semgrep_rules_absent`.
    pub fn semgrep_rule_problems(&self) -> Vec<String> {
        if self.semgrep_rule_paths.is_empty() {
            return vec!["security_gate.semgrep_rule_paths must be a non-empty list".into()];
        }
        self.semgrep_rule_paths
            .iter()
            .filter_map(|rule| self.absent_path(rule, "security_gate.semgrep_rule_paths entry").err())
            .collect()
    }

    /// The list file name for an ecosystem; the ecosystems are the keys of the config map only.
    pub fn guarddog_list_file(&self, ecosystem: &str) -> Result<String, String> {
        self.guarddog_list_files
            .get(ecosystem)
            .cloned()
            .ok_or_else(|| format!("unknown GuardDog ecosystem {ecosystem:?} (config guarddog_list_files)"))
    }

    pub fn stderr_block_patterns(&self) -> &[String] {
        &self.stderr_block_patterns
    }

    /// The caller variables a tool may inherit; everything else is cleared.
    pub fn env_allowlist(&self) -> &[String] {
        &self.env_allowlist
    }

    pub fn spawn_busy_retries_count(&self) -> u32 {
        self.spawn_busy_retries_count
    }

    /// Every setting the calls read that is not usable, one problem each (empty when all are set): each tool is an
    /// executable file, each store an existing directory (home-relative or absolute), the gitleaks rules file exists, the
    /// semgrep rule paths are a non-empty list of existing files or directories (home-relative or absolute), each
    /// GuardDog list file is in the lists store, and (sandboxed) bwrap is an
    /// executable file.
    pub fn settings_problems(&self) -> Vec<String> {
        // What is not installed (an engine, rules, a database or a list) is not a problem here: the scan that needs it is
        // skipped with a warning. What is there must be usable, and a broken setting is a problem.
        let mut problems = Vec::new();
        for name in TOOLS {
            match self.tool_absent(name) {
                Ok(true) => {}
                Ok(false) => {
                    if let Err(problem) = self.tool(name) {
                        problems.push(problem);
                    }
                }
                Err(problem) => problems.push(problem),
            }
        }
        for name in STORES {
            match self.store_absent(name) {
                Ok(true) => {}
                Ok(false) => match self.store(name) {
                    Ok(path) if path.is_dir() => {}
                    Ok(path) => problems.push(format!("security_gate.stores.{name} {} is not a directory", path.display())),
                    Err(problem) => problems.push(problem),
                },
                Err(problem) => problems.push(problem),
            }
        }
        match self.gitleaks_config_absent() {
            Ok(true) => {}
            Ok(false) => {
                if let Err(problem) = self.gitleaks_config() {
                    problems.push(problem);
                }
            }
            Err(problem) => problems.push(problem),
        }
        if let Isolation::Sandboxed(settings) = &self.isolation {
            problems.extend(bwrap_problem(&settings.bwrap_path));
        }
        problems.extend(self.semgrep_rule_problems());
        if let Ok(false) = self.store_absent("guarddog_lists") {
            if let Ok(store) = self.store("guarddog_lists") {
                for (ecosystem, file) in &self.guarddog_list_files {
                    let list = store.join(file);
                    match std::fs::symlink_metadata(&list) {
                        Ok(meta) if !meta.is_file() => {
                            problems.push(format!("security_gate.guarddog_list_files.{ecosystem} {} is not a file", list.display()));
                        }
                        Ok(_) => {}
                        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                        Err(e) => problems.push(format!("security_gate.guarddog_list_files.{ecosystem} {} can't be read ({e})", list.display())),
                    }
                }
            }
        }
        problems
    }
}

/// Resolves one `*` in a path component (for example a `python3.*` directory of an installed tool): the component's
/// directory is listed, and exactly one entry must match. No match (or no directory to list: the tool is not installed)
/// is None; more than one match is an error that names the matches. A path without `*` is returned as it is. Only one
/// `*` in one component is supported.
fn expand_glob(path: PathBuf, raw: &str, what: &str) -> Result<Option<PathBuf>, String> {
    let components: Vec<std::path::Component> = path.components().collect();
    let Some(index) = components
        .iter()
        .position(|component| component.as_os_str().to_string_lossy().contains('*'))
    else {
        return Ok(Some(path));
    };
    let pattern = components[index].as_os_str().to_string_lossy().to_string();
    if pattern.matches('*').count() != 1 {
        return Err(format!("{what} {raw} has a component with more than one *"));
    }
    let (prefix, suffix) = pattern.split_once('*').expect("the pattern has one *");
    let parent: PathBuf = components[..index].iter().collect();
    let entries = match std::fs::read_dir(&parent) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(format!("{what} {raw}: {} can't be listed ({e})", parent.display())),
    };
    let mut matches: Vec<PathBuf> = Vec::new();
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if name.len() >= prefix.len() + suffix.len() && name.starts_with(prefix) && name.ends_with(suffix) {
            matches.push(entry.path());
        }
    }
    matches.sort();
    let rest: PathBuf = components[index + 1..].iter().collect();
    match matches.as_slice() {
        [] => Ok(None),
        [one] => Ok(Some(one.join(rest))),
        many => {
            let names: Vec<String> = many.iter().map(|p| p.display().to_string()).collect();
            Err(format!("{what} {raw} matches {} paths: {}", many.len(), names.join(", ")))
        }
    }
}

/// The first file named `name` in the PATH directories (the file's executable bit is checked by the caller).
fn on_path(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path).map(|dir| dir.join(name)).find(|candidate| candidate.is_file())
}

fn object<'a>(value: &'a Value, what: &str) -> Result<&'a Map<String, Value>, String> {
    value
        .as_object()
        .ok_or_else(|| format!("{what} must be a JSON object"))
}

/// A map with exactly the given names (keys starting with `_` are notes and ignored).
fn names(value: &Value, expected: &[&str], what: &str) -> Result<BTreeMap<String, String>, String> {
    let map = object(value, what)?;
    let mut out = BTreeMap::new();
    for (key, v) in map {
        if key.starts_with('_') {
            continue;
        }
        if !expected.contains(&key.as_str()) {
            return Err(format!("{what} has unknown name {key}"));
        }
        let text = match v {
            Value::String(s) => s.clone(),
            Value::Number(n) => n.to_string(),
            _ => return Err(format!("{what}.{key} must be a string or number")),
        };
        out.insert(key.clone(), text);
    }
    for name in expected {
        if !out.contains_key(*name) {
            return Err(format!("{what}.{name} is missing"));
        }
    }
    Ok(out)
}

/// The lockfile names `scan` looks for in its paths: osv (one list), cargo-audit (one list), and guarddog per ecosystem
/// (each ecosystem must be one of the guarddog list file ecosystems).
type ScanLockfiles = (Vec<String>, Vec<String>, BTreeMap<String, Vec<String>>);

fn scan_lockfiles(value: &Value, ecosystems: &BTreeMap<String, String>) -> Result<ScanLockfiles, String> {
    let what = "security_gate.scan_lockfiles";
    let map = object(value, what)?;
    let file_names = |key: &str| -> Result<Vec<String>, String> {
        let names = string_list(map.get(key).ok_or_else(|| format!("{what}.{key} is missing"))?, &format!("{what}.{key}"))?;
        for name in &names {
            if name.is_empty() || name.contains('/') || name.starts_with('-') {
                return Err(format!("{what}.{key} holds {name:?}, which is not a plain file name"));
            }
        }
        Ok(names)
    };
    let osv = file_names("osv")?;
    let cargo_audit = file_names("cargo_audit")?;
    let guarddog_map = object(map.get("guarddog").ok_or_else(|| format!("{what}.guarddog is missing"))?, &format!("{what}.guarddog"))?;
    let mut guarddog = BTreeMap::new();
    for (eco, names) in guarddog_map {
        if eco.starts_with('_') {
            continue;
        }
        if !ecosystems.contains_key(eco) {
            return Err(format!("{what}.guarddog.{eco} is not an ecosystem of security_gate.guarddog_list_files"));
        }
        let list = string_list(names, &format!("{what}.guarddog.{eco}"))?;
        guarddog.insert(eco.clone(), list);
    }
    Ok((osv, cargo_audit, guarddog))
}

/// `guarddog_approved_wheels`: SHA-256 -> {package, rules, reason}. Each field is needed, so an approval always says what
/// was accepted and why, and it holds for that file and those rules only.
fn approved_wheels(value: &Value) -> Result<BTreeMap<String, Vec<String>>, String> {
    let what = "security_gate.guarddog_approved_wheels";
    let mut out = BTreeMap::new();
    for (sha256, entry) in object(value, what)? {
        if sha256.starts_with('_') {
            continue;
        }
        if sha256.len() != 64 || !sha256.chars().all(|c| matches!(c, '0'..='9' | 'a'..='f')) {
            return Err(format!("{what} key {sha256:?} is not a lowercase SHA-256"));
        }
        let entry = object(entry, &format!("{what}.{sha256}"))?;
        for key in ["package", "reason"] {
            if entry.get(key).and_then(Value::as_str).is_none_or(str::is_empty) {
                return Err(format!("{what}.{sha256}.{key} must be a non-empty string"));
            }
        }
        let rules = string_list(
            entry.get("rules").ok_or_else(|| format!("{what}.{sha256}.rules is missing"))?,
            &format!("{what}.{sha256}.rules"),
        )?;
        out.insert(sha256.clone(), rules);
    }
    Ok(out)
}

fn list_files(value: &Value) -> Result<BTreeMap<String, String>, String> {
    let what = "security_gate.guarddog_list_files";
    let map = object(value, what)?;
    let mut out = BTreeMap::new();
    for (eco, file) in map {
        if eco.starts_with('_') {
            continue;
        }
        let plain_name = !eco.is_empty()
            && eco.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-');
        if !plain_name {
            return Err(format!("{what} ecosystem name {eco:?} must be lowercase words"));
        }
        let text = file
            .as_str()
            .filter(|s| !s.is_empty() && !s.contains('/') && !s.starts_with('-'))
            .ok_or_else(|| format!("{what}.{eco} must be a plain file name"))?;
        out.insert(eco.clone(), text.to_string());
    }
    if out.is_empty() {
        return Err(format!("{what} is empty"));
    }
    Ok(out)
}

fn exit_codes(value: &Value) -> Result<BTreeMap<String, ExitCodes>, String> {
    let what = "security_gate.exit_codes";
    let map = object(value, what)?;
    let mut out = BTreeMap::new();
    for gate in GATES {
        let entry = object(
            map.get(gate).ok_or_else(|| format!("{what}.{gate} is missing"))?,
            &format!("{what}.{gate}"),
        )?;
        let codes = ExitCodes::checked(
            &format!("{what}.{gate}"),
            int_list(entry.get("pass"), &format!("{what}.{gate}.pass"))?,
            int_list(entry.get("block"), &format!("{what}.{gate}.block"))?,
        )?;
        if gate == "gitleaks" && codes.block.len() != 1 {
            return Err(format!("{what}.gitleaks.block must name exactly one code (it is gitleaks --exit-code)"));
        }
        out.insert(gate.to_string(), codes);
    }
    Ok(out)
}

/// The exit code of a skipped run: exactly one code, not one the report uses (0 pass, 1 block, 2 error) and not a pass or
/// block code of any gate, so a skip can never read as a result.
fn skipped_code(value: &Value, exit_codes: &BTreeMap<String, ExitCodes>) -> Result<i32, String> {
    let what = "security_gate.skipped_exit_codes";
    let codes = int_list(Some(value), what)?;
    let code = match codes.as_slice() {
        [code] => *code,
        _ => return Err(format!("{what} must hold exactly one exit code")),
    };
    if !(3..=255).contains(&code) {
        return Err(format!("{what} {code} must be 3 to 255: 0, 1 and 2 are the report's own exit codes"));
    }
    if let Some((gate, _)) = exit_codes
        .iter()
        .find(|(_, codes)| codes.pass.contains(&code) || codes.block.contains(&code))
    {
        return Err(format!("{what} {code} is a pass or block code of {gate}"));
    }
    Ok(code)
}

fn string_list(value: &Value, what: &str) -> Result<Vec<String>, String> {
    let items = value
        .as_array()
        .ok_or_else(|| format!("{what} must be a JSON array"))?;
    items
        .iter()
        .map(|v| {
            v.as_str()
                .map(str::to_string)
                .ok_or_else(|| format!("{what} must hold strings"))
        })
        .collect()
}

fn env_names(section: &Map<String, Value>) -> Result<Vec<String>, String> {
    let what = "security_gate.env_allowlist";
    let names = config_values::strings(section, what)?;
    for name in &names {
        let plain = !name.is_empty()
            && !name.starts_with(|c: char| c.is_ascii_digit())
            && name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_');
        if !plain {
            return Err(format!("{what} has an invalid variable name {name:?}"));
        }
    }
    Ok(names)
}

fn int_list(value: Option<&Value>, what: &str) -> Result<Vec<i32>, String> {
    let items = value
        .and_then(Value::as_array)
        .ok_or_else(|| format!("{what} must be a JSON array"))?;
    items
        .iter()
        .map(|v| {
            v.as_i64()
                .and_then(|n| i32::try_from(n).ok())
                .ok_or_else(|| format!("{what} must hold integers"))
        })
        .collect()
}

fn positive(text: Option<&str>, what: &str) -> Result<u64, String> {
    text.and_then(|t| t.parse::<u64>().ok())
        .filter(|n| *n > 0)
        .ok_or_else(|| format!("{what} must be a positive integer"))
}
