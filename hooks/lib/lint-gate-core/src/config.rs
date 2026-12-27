//! The `lint_gate` section of `config/home.json`. Every value is read from config; the parser rejects missing,
//! unknown or malformed values and checks what it can at load (exit-code lists), so a bad config is never run.

use crate::sandbox::Isolation;
use gate_runner_core::config_values;
use gate_runner_core::ExitCodes;
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

/// Tool keys the gate runs: `ruff` (Python lint), `cargo` (runs clippy), `pyright` (Python type check), `biome` (TS/JS
/// lint), `tsc` (TypeScript type check) and `golangci-lint` (Go lint).
pub const TOOLS: [&str; 6] = ["ruff", "cargo", "pyright", "biome", "tsc", "golangci-lint"];
/// The clippy rule template in the gate's directory. Its name is not `clippy.toml` on purpose: clippy reads a crate's own
/// `clippy.toml` from the crate directory, and the lint-gate crate lives in that directory, so a template named
/// `clippy.toml` would break a plain `cargo clippy` there. Each clippy run gets it rendered as `clippy.toml`.
pub const CLIPPY_TEMPLATE: &str = "clippy.toml.template";
/// Gate names that have an exit-code entry in `exit_codes`.
pub const GATES: [&str; 6] = ["ruff", "clippy", "pyright", "biome", "tsc", "golangci-lint"];
/// The reasons a run is skipped: the keys of `lint_gate.skip_messages`.
pub const NOT_INSTALLED: &str = "not_installed";
pub const NO_NODE_MODULES: &str = "no_node_modules";
pub const NO_PYTHON_ENV: &str = "no_python_env";
const REQUIRED: &[&str] = &[
    "tools",
    "ruff_rule_file",
    "clippy_flags",
    "cognitive_complexity_max",
    "pyright_rule_file",
    "pyright_flags",
    "biome_rule_file",
    "biome_flags",
    "tsc_flags",
    "golangci_rule_file",
    "golangci_flags",
    "spawn_busy_retries_count",
    "env_allowlist",
    "sandbox_read",
    "exit_codes",
    "skipped_exit_codes",
    "node_modules_dir_name",
    "repo_root_marker",
    "python_env_variable",
    "python_env_dir_names",
    "skip_messages",
    "skip_checks",
];

/// The read-only paths of each tool (`lint_gate.sandbox_read`).
type ReadPaths = BTreeMap<String, Vec<String>>;

#[derive(Clone, Debug)]
pub struct Config {
    /// The Claude home root that home-relative path settings resolve against.
    home: PathBuf,
    tools: BTreeMap<String, String>,
    ruff_rule_file: String,
    clippy_flags: Vec<String>,
    cognitive_complexity_max: u64,
    quality: QualityLimits,
    pyright_rule_file: String,
    pyright_flags: Vec<String>,
    biome_rule_file: String,
    biome_flags: Vec<String>,
    tsc_flags: Vec<String>,
    golangci_rule_file: String,
    golangci_flags: Vec<String>,
    spawn_busy_retries_count: u32,
    env_allowlist: Vec<String>,
    /// The paths of the machine each tool reads besides itself and the project (`lint_gate.sandbox_read`).
    pub(crate) sandbox_read: ReadPaths,
    /// Set by `Sandbox::around`.
    pub(crate) isolation: Isolation,
    exit_codes: BTreeMap<String, ExitCodes>,
    skipped_exit_code: i32,
    node_modules_dir_name: String,
    repo_root_marker: String,
    python_env_variable: String,
    python_env_dir_names: Vec<String>,
    skip_messages: BTreeMap<String, String>,
    skip_checks: BTreeMap<String, String>,
}

impl Config {
    /// `quality` is the home's `quality` section: the function-length, parameter-count, nesting and line-length limits are read from it (one
    /// copy of each number, shared with the lint-gate own check). `home` is the Claude home root: the base of every home-relative
    /// path setting (`ruff_rule_file`). The tools of this config run unsandboxed, with the caller's runner: the CLI adds
    /// the sandbox (`Sandbox::around`), always.
    ///
    /// # Errors
    ///
    /// A section that is not a JSON object, a missing, unknown or malformed key, a flag list that names a flag the gate
    /// sets itself, exit codes that overlap or are not integers, or a quality limit that is missing or not a whole
    /// number from 1 to `u32::MAX`.
    pub fn from_section(section: &Value, quality: &Value, home: &Path) -> Result<Config, String> {
        let quality = quality_limits(quality)?;
        let map = object(section, "lint_gate")?;
        check_keys(map)?;
        let tools = tool_map(&map["tools"])?;
        let Files {
            ruff_rule_file, clippy_flags, cognitive_complexity_max, pyright_rule_file, pyright_flags, biome_rule_file,
            biome_flags, tsc_flags, golangci_rule_file, golangci_flags,
        } = read_files(map)?;
        let exit_codes = exit_codes(&map["exit_codes"])?;
        let SkipSettings {
            skipped_exit_code, node_modules_dir_name, repo_root_marker, python_env_variable, python_env_dir_names,
            skip_messages, skip_checks,
        } = read_skip(map, &exit_codes)?;
        // Checked against u32::MAX by the shared reader, so the conversion cannot fail.
        let spawn_busy_retries_count = u32::try_from(config_values::whole(
            map,
            "lint_gate.spawn_busy_retries_count",
            0,
            Some(u64::from(u32::MAX)),
        )?)
        .map_err(|_| "lint_gate.spawn_busy_retries_count is too large".to_string())?;
        let (env_allowlist, sandbox_read) = tool_access(map)?;
        Ok(Config {
            home: home.to_path_buf(), tools, ruff_rule_file, clippy_flags, cognitive_complexity_max, quality,
            pyright_rule_file, pyright_flags, biome_rule_file, biome_flags, tsc_flags, golangci_rule_file, golangci_flags, spawn_busy_retries_count, env_allowlist,
            sandbox_read, isolation: Isolation::Unsandboxed,
            exit_codes, skipped_exit_code, node_modules_dir_name, repo_root_marker, python_env_variable,
            python_env_dir_names, skip_messages, skip_checks,
        })
    }

    /// Whether the tool is installed, for the skip rule (`skip::installed`): `Ok(false)` when its path is empty or names
    /// no file (not installed or not configured). A path that exists is `Ok(true)` even when it is not executable: `tool`
    /// then gives the error.
    ///
    /// # Errors
    ///
    /// The name is not in `lint_gate.tools`, the path is relative, or it can't be read for another reason.
    pub fn tool_installed(&self, name: &str) -> Result<bool, String> {
        let raw = self
            .tools
            .get(name)
            .ok_or_else(|| format!("no tool {name} in lint_gate.tools"))?;
        if raw.is_empty() {
            return Ok(false);
        }
        let path = PathBuf::from(raw);
        if !path.is_absolute() {
            return Err(format!("tool path for {name} is not absolute: {raw}"));
        }
        match std::fs::metadata(&path) {
            Ok(_) => Ok(true),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(e) => Err(format!("tool {name} at {raw} can't be read ({e})")),
        }
    }

    /// The tool's absolute path.
    ///
    /// # Errors
    ///
    /// The name is not in `lint_gate.tools`, or its path is empty, relative, unreadable or not an executable file. (An
    /// empty path or a missing file is not an error for the gate: `tool_installed` tells it, and the run is skipped.)
    pub fn tool(&self, name: &str) -> Result<PathBuf, String> {
        let raw = self
            .tools
            .get(name)
            .ok_or_else(|| format!("no tool {name} in lint_gate.tools"))?;
        if raw.is_empty() {
            return Err(format!("tool path for {name} is empty in lint_gate.tools"));
        }
        let path = PathBuf::from(raw);
        if !path.is_absolute() {
            return Err(format!("tool path for {name} is not absolute: {raw}"));
        }
        let meta = std::fs::metadata(&path).map_err(|e| format!("tool {name} at {raw} can't be read ({e})"))?;
        if !meta.is_file() || meta.permissions().mode() & 0o111 == 0 {
            return Err(format!("tool {name} at {raw} is not an executable file"));
        }
        Ok(path)
    }

    /// The ruff rule file passed to every ruff run. A relative value is taken from the home root, an absolute one as
    /// it is.
    ///
    /// # Errors
    ///
    /// The value is empty, has a `..` component, or is not an existing file.
    pub fn ruff_rule_file(&self) -> Result<PathBuf, String> {
        gate_runner_core::home::file(&self.home, &self.ruff_rule_file, "lint_gate.ruff_rule_file")
    }

    /// The gate's own directory: the one that holds ruff.toml (the rule file's parent) and the clippy rule template
    /// (`CLIPPY_TEMPLATE`), so a home-relative rule file also gives the clippy directory. The clippy run gets a copy of
    /// that template rendered into its scratch directory (`CLIPPY_CONF_DIR`), so the checked crate's own clippy.toml is
    /// never read.
    ///
    /// # Errors
    ///
    /// The rule file has no directory, or that directory holds no clippy template.
    pub fn gate_dir(&self) -> Result<PathBuf, String> {
        let rule_file = self.ruff_rule_file()?;
        let dir = rule_file
            .parent()
            .ok_or_else(|| format!("lint_gate.ruff_rule_file {} has no directory", rule_file.display()))?
            .to_path_buf();
        if !dir.join(CLIPPY_TEMPLATE).is_file() {
            return Err(format!("{} has no {CLIPPY_TEMPLATE} (the gate's own clippy rule template)", dir.display()));
        }
        Ok(dir)
    }

    /// The clippy lint flags after `--`; they always replace any loosening in the repo's own clippy config.
    #[must_use]
    pub fn clippy_flags(&self) -> &[String] {
        &self.clippy_flags
    }

    /// The cognitive-complexity limit shared by clippy, biome and golangci-lint (`lint_gate.cognitive_complexity_max`).
    #[must_use]
    pub fn cognitive_complexity_max(&self) -> u64 {
        self.cognitive_complexity_max
    }

    /// The limits read from the home's `quality` section (`QualityLimits`).
    #[must_use]
    pub fn quality(&self) -> &QualityLimits {
        &self.quality
    }

    /// The Biome rule template (`biome.json`). Biome reads its config by that name from a directory, so the gate
    /// renders this file into a scratch directory and passes that directory with `--config-path`; the checked tree's
    /// biome.json or biome.jsonc is never read.
    ///
    /// # Errors
    ///
    /// The rule file is not named biome.json, or the path does not resolve (see `ruff_rule_file`).
    pub fn biome_rule_template(&self) -> Result<PathBuf, String> {
        let file = gate_runner_core::home::file(&self.home, &self.biome_rule_file, "lint_gate.biome_rule_file")?;
        if file.file_name() != Some(std::ffi::OsStr::new("biome.json")) {
            return Err(format!("lint_gate.biome_rule_file {} must be named biome.json", file.display()));
        }
        Ok(file)
    }

    /// The pyright rule file (a pyrightconfig.json), passed with `--project`, so the checked tree's config is never read.
    ///
    /// # Errors
    ///
    /// The path does not resolve (see `ruff_rule_file`).
    pub fn pyright_rule_file(&self) -> Result<PathBuf, String> {
        gate_runner_core::home::file(&self.home, &self.pyright_rule_file, "lint_gate.pyright_rule_file")
    }

    /// The pyright flags (output format); the rule file and the targets are added by the gate.
    #[must_use]
    pub fn pyright_flags(&self) -> &[String] {
        &self.pyright_flags
    }

    /// The biome flags (`lint` options, the reporter included); the config path is added by the gate.
    #[must_use]
    pub fn biome_flags(&self) -> &[String] {
        &self.biome_flags
    }

    /// The tsc flags: `--noEmit` and `--strict` are required here, so strict mode is on the command line.
    #[must_use]
    pub fn tsc_flags(&self) -> &[String] {
        &self.tsc_flags
    }

    /// The golangci-lint rule template (`golangci.yml`). The gate renders it into a scratch directory and passes the
    /// rendered file with `--config`, so the checked module's own config is never read.
    ///
    /// # Errors
    ///
    /// The path does not resolve (see `ruff_rule_file`).
    pub fn golangci_rule_file(&self) -> Result<PathBuf, String> {
        gate_runner_core::home::file(&self.home, &self.golangci_rule_file, "lint_gate.golangci_rule_file")
    }

    /// The golangci-lint flags of the `run` subcommand (output format and exit code for issues).
    #[must_use]
    pub fn golangci_flags(&self) -> &[String] {
        &self.golangci_flags
    }

    /// The caller variables a tool may inherit; everything else is cleared.
    #[must_use]
    pub fn env_allowlist(&self) -> &[String] {
        &self.env_allowlist
    }

    #[must_use]
    pub fn spawn_busy_retries_count(&self) -> u32 {
        self.spawn_busy_retries_count
    }

    /// The exit code of a skipped run (`lint_gate.skipped_exit_codes`, one code).
    #[must_use]
    pub fn skipped_exit_code(&self) -> i32 {
        self.skipped_exit_code
    }

    /// The directory the tsc probe looks for at or above a target (`lint_gate.node_modules_dir_name`).
    #[must_use]
    pub fn node_modules_dir_name(&self) -> &str {
        &self.node_modules_dir_name
    }

    /// The file or directory that marks the repo root (`lint_gate.repo_root_marker`).
    #[must_use]
    pub fn repo_root_marker(&self) -> &str {
        &self.repo_root_marker
    }

    /// The variable that marks an active Python environment (`lint_gate.python_env_variable`).
    #[must_use]
    pub fn python_env_variable(&self) -> &str {
        &self.python_env_variable
    }

    /// The directories that mark a Python environment at the repo root (`lint_gate.python_env_dir_names`).
    #[must_use]
    pub fn python_env_dir_names(&self) -> &[String] {
        &self.python_env_dir_names
    }

    /// The warning of a skipped run: the `reason` template of `lint_gate.skip_messages` with `{tool}` (the gate name) and
    /// `{checks}` (the gate's `lint_gate.skip_checks` entry) filled in.
    #[must_use]
    pub fn skip_warning(&self, reason: &str, gate: &str) -> String {
        let template = self.skip_messages.get(reason).map_or("", String::as_str);
        let checks = self.skip_checks.get(gate).map_or("", String::as_str);
        template.replace("{tool}", gate).replace("{checks}", checks)
    }

    /// The gate's exit codes; an unknown gate has none, so every exit is an error there.
    #[must_use]
    pub fn exit_codes(&self, gate: &str) -> ExitCodes {
        self.exit_codes
            .get(gate)
            .cloned()
            .unwrap_or(ExitCodes { pass: vec![], block: vec![] })
    }
}

/// The rule files, flags and cognitive limit of the gate's tools, each checked (`from_section` destructures them).
struct Files {
    ruff_rule_file: String,
    clippy_flags: Vec<String>,
    cognitive_complexity_max: u64,
    pyright_rule_file: String,
    pyright_flags: Vec<String>,
    biome_rule_file: String,
    biome_flags: Vec<String>,
    tsc_flags: Vec<String>,
    golangci_rule_file: String,
    golangci_flags: Vec<String>,
}

/// The skip rule's settings, each checked (`from_section` destructures them).
struct SkipSettings {
    skipped_exit_code: i32,
    node_modules_dir_name: String,
    repo_root_marker: String,
    python_env_variable: String,
    python_env_dir_names: Vec<String>,
    skip_messages: BTreeMap<String, String>,
    skip_checks: BTreeMap<String, String>,
}

/// The keys of the section: no unknown key (a `_` key is a note), and every required key present.
fn check_keys(map: &Map<String, Value>) -> Result<(), String> {
    let unknown: Vec<&String> = map
        .keys()
        .filter(|k| !k.starts_with('_') && !REQUIRED.contains(&k.as_str()))
        .collect();
    if !unknown.is_empty() {
        return Err(format!("lint_gate has unknown key(s) {unknown:?}"));
    }
    for &key in REQUIRED {
        if !map.contains_key(key) {
            return Err(format!("lint_gate.{key} is missing"));
        }
    }
    Ok(())
}

/// The rule files, the flag lists (no flag the gate sets itself) and the cognitive-complexity limit.
fn read_files(map: &Map<String, Value>) -> Result<Files, String> {
    let clippy_flags = config_values::strings(map, "lint_gate.clippy_flags")?;
    if clippy_flags.is_empty() {
        return Err("lint_gate.clippy_flags is empty".into());
    }
    let pyright_flags = config_values::strings(map, "lint_gate.pyright_flags")?;
    reject_flags("lint_gate.pyright_flags", &pyright_flags, &["-p", "--project"])?;
    let biome_flags = config_values::strings(map, "lint_gate.biome_flags")?;
    reject_flags("lint_gate.biome_flags", &biome_flags, &["--config-path"])?;
    let tsc_flags = config_values::strings(map, "lint_gate.tsc_flags")?;
    for required in ["--noEmit", "--strict"] {
        if !tsc_flags.iter().any(|f| f == required) {
            return Err(format!("lint_gate.tsc_flags must hold {required}"));
        }
    }
    reject_flags("lint_gate.tsc_flags", &tsc_flags, &["-p", "--project", "-b", "--build"])?;
    let golangci_flags = config_values::strings(map, "lint_gate.golangci_flags")?;
    reject_flags("lint_gate.golangci_flags", &golangci_flags, &["--config", "--no-config"])?;
    Ok(Files {
        ruff_rule_file: config_values::text(map, "lint_gate.ruff_rule_file")?.to_string(),
        clippy_flags,
        cognitive_complexity_max: config_values::whole(map, "lint_gate.cognitive_complexity_max", 1, Some(255))?,
        pyright_rule_file: config_values::text(map, "lint_gate.pyright_rule_file")?.to_string(),
        pyright_flags,
        biome_rule_file: config_values::text(map, "lint_gate.biome_rule_file")?.to_string(),
        biome_flags,
        tsc_flags,
        golangci_rule_file: config_values::text(map, "lint_gate.golangci_rule_file")?.to_string(),
        golangci_flags,
    })
}

/// The skip rule's settings: the skipped run's exit code (no pass or block code of a gate), the names the skip probes
/// look for, the Python environment variable and directories, and the two text tables.
fn read_skip(map: &Map<String, Value>, exit_codes: &BTreeMap<String, ExitCodes>) -> Result<SkipSettings, String> {
    let skipped = match map.get("skipped_exit_codes") {
        Some(value) => int_list(Some(value), "lint_gate.skipped_exit_codes")?,
        None => vec![3],
    };
    let skipped_exit_code = match skipped.as_slice() {
        [code] if (0..=255).contains(code) => *code,
        _ => return Err("lint_gate.skipped_exit_codes must hold exactly one exit code, 0 to 255".into()),
    };
    if let Some((gate, codes)) = exit_codes
        .iter()
        .find(|(_, codes)| codes.pass.contains(&skipped_exit_code) || codes.block.contains(&skipped_exit_code))
    {
        return Err(format!("lint_gate.skipped_exit_codes {skipped_exit_code} is a pass or block code of {gate} {codes:?}"));
    }
    let node_modules_dir_name = dir_name(map, "lint_gate.node_modules_dir_name")?;
    let repo_root_marker = config_values::text(map, "lint_gate.repo_root_marker")?.to_string();
    if repo_root_marker.is_empty() || repo_root_marker.contains('/') {
        return Err("lint_gate.repo_root_marker must be a file or directory name".into());
    }
    let python_env_variable = config_values::text(map, "lint_gate.python_env_variable")?.to_string();
    if python_env_variable.is_empty() || python_env_variable.contains('=') {
        return Err("lint_gate.python_env_variable must be a variable name".into());
    }
    let python_env_dir_names = config_values::strings(map, "lint_gate.python_env_dir_names")?
        .iter()
        .map(|name| dir_name_of(name, "lint_gate.python_env_dir_names"))
        .collect::<Result<Vec<String>, String>>()?;
    let skip_messages = text_map(map, "lint_gate.skip_messages", &[NOT_INSTALLED, NO_NODE_MODULES, NO_PYTHON_ENV])?;
    let skip_checks = text_map(map, "lint_gate.skip_checks", &GATES)?;
    Ok(SkipSettings {
        skipped_exit_code,
        node_modules_dir_name,
        repo_root_marker,
        python_env_variable,
        python_env_dir_names,
        skip_messages,
        skip_checks,
    })
}

/// The quality limits the native rules take, each `quality.<name>_max` of the home's `quality` section.
#[derive(Clone, Debug)]
pub struct QualityLimits {
    /// The function-length limit in lines: clippy's too-many-lines threshold.
    pub function_lines: u64,
    /// The parameter-count limit: ruff's max-args and clippy's too-many-arguments threshold.
    pub params: u64,
    /// The block-nesting limit: clippy's excessive-nesting-threshold.
    pub nesting: u64,
    /// The line-length limit in columns: ruff's max-line-length (E501).
    pub line_length: u64,
}

/// The quality limits the native rules take, each a whole number from 1 to `u32::MAX` (a value that a TOML integer of
/// any linter holds).
fn quality_limits(quality: &Value) -> Result<QualityLimits, String> {
    let map = object(quality, "quality")?;
    let max = Some(u64::from(u32::MAX));
    Ok(QualityLimits {
        function_lines: config_values::whole(map, "quality.function_lines_max", 1, max)?,
        params: config_values::whole(map, "quality.params_max", 1, max)?,
        nesting: config_values::whole(map, "quality.nesting_max", 1, max)?,
        line_length: config_values::whole(map, "quality.line_length_max", 1, max)?,
    })
}

/// Flags that would let the checked tree or the flag list pick its own config or project: an error when present
/// (the name is the part before `=`, so `--config-path=x` is caught too).
fn reject_flags(what: &str, flags: &[String], forbidden: &[&str]) -> Result<(), String> {
    for flag in flags {
        let name = flag.split('=').next().unwrap_or("");
        if forbidden.contains(&name) {
            return Err(format!("{what} must not hold {name}: the gate sets its own config"));
        }
    }
    Ok(())
}

fn object<'a>(value: &'a Value, what: &str) -> Result<&'a Map<String, Value>, String> {
    value.as_object().ok_or_else(|| format!("{what} must be a JSON object"))
}

/// A directory name (one path component, not `.` or `..`) at `path`.
fn dir_name(section: &Map<String, Value>, path: &str) -> Result<String, String> {
    dir_name_of(config_values::text(section, path)?, path)
}

fn dir_name_of(name: &str, what: &str) -> Result<String, String> {
    if name.is_empty() || name == "." || name == ".." || name.contains('/') {
        return Err(format!("{what} must hold a directory name, not a path: {name:?}"));
    }
    Ok(name.to_string())
}

/// An object of text messages at `path` that holds exactly the `names` (keys starting with `_` are notes).
fn text_map(section: &Map<String, Value>, path: &str, names: &[&str]) -> Result<BTreeMap<String, String>, String> {
    let map = config_values::object(section, path)?;
    let unknown: Vec<&String> = map
        .keys()
        .filter(|k| !k.starts_with('_') && !names.contains(&k.as_str()))
        .collect();
    if !unknown.is_empty() {
        return Err(format!("{path} has unknown key(s) {unknown:?}"));
    }
    let mut out = BTreeMap::new();
    for name in names {
        let text = config_values::text(map, &format!("{path}.{name}"))?;
        if text.is_empty() {
            return Err(format!("{path}.{name} is empty"));
        }
        out.insert((*name).to_string(), text.to_string());
    }
    Ok(out)
}

fn tool_map(value: &Value) -> Result<BTreeMap<String, String>, String> {
    let what = "lint_gate.tools";
    let map = object(value, what)?;
    let mut out = BTreeMap::new();
    for (key, v) in map {
        if key.starts_with('_') {
            continue;
        }
        if !TOOLS.contains(&key.as_str()) {
            return Err(format!("{what} has unknown name {key}"));
        }
        let text = v.as_str().ok_or_else(|| format!("{what}.{key} must be a string"))?;
        out.insert(key.clone(), text.to_string());
    }
    for name in TOOLS {
        if !out.contains_key(name) {
            return Err(format!("{what}.{name} is missing"));
        }
    }
    Ok(out)
}

/// What a tool gets from the machine: the caller's variables by name, and its read-only paths.
fn tool_access(section: &Map<String, Value>) -> Result<(Vec<String>, ReadPaths), String> {
    Ok((env_names(section)?, sandbox_read(section)?))
}

/// The read-only paths of each tool: one list per tool, each path absolute or in the home (`~/`), never the home itself.
fn sandbox_read(section: &Map<String, Value>) -> Result<ReadPaths, String> {
    let what = "lint_gate.sandbox_read";
    let map = config_values::object(section, what)?;
    if let Some(unknown) = map.keys().find(|key| !key.starts_with('_') && !TOOLS.contains(&key.as_str())) {
        return Err(format!("{what} has unknown name {unknown}"));
    }
    let mut out = BTreeMap::new();
    for tool in TOOLS {
        let paths = config_values::strings(map, &format!("{what}.{tool}"))?;
        let named = |path: &String| path.strip_prefix("~/").or_else(|| path.strip_prefix('/')).is_some_and(|rest| !rest.is_empty());
        if let Some(bad) = paths.iter().find(|path| !named(path) || path.split('/').any(|part| part == "..")) {
            return Err(format!("{what}.{tool} must hold absolute or ~/ paths without '..': {bad:?}"));
        }
        out.insert(tool.to_string(), paths);
    }
    Ok(out)
}

fn exit_codes(value: &Value) -> Result<BTreeMap<String, ExitCodes>, String> {
    let what = "lint_gate.exit_codes";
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
        out.insert(gate.to_string(), codes);
    }
    Ok(out)
}

fn env_names(section: &Map<String, Value>) -> Result<Vec<String>, String> {
    let what = "lint_gate.env_allowlist";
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
