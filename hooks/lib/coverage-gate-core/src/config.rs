//! The home values a coverage run reads from config/home.json, with config/local.json merged over it (the merge and the
//! mode rule are gate-runner-core's config_merge). Every value comes from config: a missing or malformed one is an
//! error, never a default. Python: qg_common.homeProfiles, homeconfig.load("quality"/"toolchains"), and the
//! gate_sandbox settings runCommand reads (env_pass, env_set).

use gate_runner_core::config_merge::load;
use gate_runner_core::config_values;
use gate_runner_core::ledger::settings::from_hooks;
use gate_runner_core::ledger::{LedgerError, Settings as LedgerSettings};
use gate_runner_core::sandbox::{env_set, settings_from_section, start_settings, Settings, StartSettings};
use serde_json::{Map, Value};
use std::collections::BTreeMap;
use std::path::Path;

extern "C" {
    // libc's getuid(2), declared here as gate-runner-core declares kill(2): the crate needs no libc dependency.
    fn getuid() -> u32;
}

/// This process's user id: what fills {uid} in suite_ledger_dir (suite_ledger.settings' os.getuid()).
pub fn current_uid() -> u32 {
    // nosemgrep: unsafe-usage — SAFETY: getuid(2) takes no arguments and cannot fail.
    unsafe { getuid() }
}

/// The toolchains key of the profiles for a repo that chooses the language.
const CHOSEN: &str = "chosen_languages";

/// The home values one coverage run needs.
#[derive(Clone, Debug)]
pub struct HomeConfig {
    /// toolchains.tools: tool name -> program as configured (a bare name, or an absolute or ~ path).
    pub tools: BTreeMap<String, String>,
    /// toolchains.languages: each language's profile, "_" keys and scratch_exclude left out (languageConfigs).
    pub profiles: BTreeMap<String, Map<String, Value>>,
    /// toolchains.chosen_languages, in the same form: profiles that count only in a repo that chooses the language.
    pub chosen_profiles: BTreeMap<String, Map<String, Value>>,
    /// quality.coverage_workers_count: the count a {workers} grant asks the suite ledger for (the most it grants).
    pub workers_count: u32,
    /// quality.reason_max_chars: the characters of the failed-test names a block message lists (the rest is counted).
    pub reason_max_chars: usize,
    /// quality.error_tail_chars: the characters of the output's last lines an error message shows when the command's
    /// exit code is no result (the whole output goes to the output log).
    pub error_tail_chars: usize,
    /// config/home.json hooks with local.json merged: the suite ledger's settings. Read when a grant is made
    /// (ledger_settings), so a bad or missing value fails that grant, not the load (Python: suite_ledger.settings).
    pub hooks: Value,
    /// security_gate.spawn_busy_retries_count: how often a spawn failing with ETXTBSY is retried (the shared runner).
    pub spawn_retries: u32,
    /// gate_sandbox.env_pass: caller variables the command inherits, by name.
    pub env_pass: Vec<String>,
    /// gate_sandbox.env_set: variables every command gets.
    pub env_set: Vec<(String, String)>,
    /// The gate_sandbox values the coverage command runs under (gate-runner-core's sandbox layer).
    pub sandbox: Settings,
}

impl HomeConfig {
    /// Loads `<home>/config/home.json`, with the mode's local file merged over it.
    pub fn load(home: &Path) -> Result<HomeConfig, String> {
        let doc = load(home)?;
        let toolchains = section(&doc, "toolchains")?;
        let quality = section(&doc, "quality")?;
        let gate = section(&doc, "security_gate")?;
        let sandbox = section(&doc, "gate_sandbox")?;
        let limits = QualityLimits::read(quality)?;
        let (mut tools, mut sandbox_settings) = (tools(toolchains)?, settings_from_section(&doc["gate_sandbox"])?);
        add_wheels(&doc, &mut tools, &mut sandbox_settings);
        let (profiles, chosen_profiles) = all_profiles(toolchains)?;
        Ok(HomeConfig {
            tools,
            profiles,
            chosen_profiles,
            workers_count: limits.workers_count,
            reason_max_chars: limits.reason_max_chars,
            error_tail_chars: limits.error_tail_chars,
            spawn_retries: config_values::whole(gate, "security_gate.spawn_busy_retries_count", 0, Some(u64::from(u32::MAX)))?
                as u32,
            env_pass: config_values::strings(sandbox, "gate_sandbox.env_pass")?,
            env_set: env_set(sandbox)?,
            sandbox: sandbox_settings,
            hooks: doc.get("hooks").cloned().unwrap_or(Value::Null),
        })
    }

    /// The suite ledger's settings from the hooks section (suite_ledger.settings): a missing or out-of-range key is an
    /// error naming it.
    pub fn ledger_settings(&self) -> Result<LedgerSettings, LedgerError> {
        from_hooks(&self.hooks, current_uid())
    }
}

/// The quality values a coverage run reads (HomeConfig's fields of the same names).
struct QualityLimits {
    workers_count: u32,
    reason_max_chars: usize,
    error_tail_chars: usize,
}

impl QualityLimits {
    fn read(quality: &Map<String, Value>) -> Result<QualityLimits, String> {
        // The u32 bounds are checked by the shared reader, so the narrowing below cannot truncate.
        let workers = config_values::whole(quality, "quality.coverage_workers_count", 1, Some(u64::from(u32::MAX)))?;
        Ok(QualityLimits {
            workers_count: workers as u32,
            reason_max_chars: config_values::whole(quality, "quality.reason_max_chars", 1, None)? as usize,
            error_tail_chars: config_values::whole(quality, "quality.error_tail_chars", 1, None)? as usize,
        })
    }
}

/// What the start of a bwrap line reads from the config of `home`: of the gates, or of the other path named. A bad value of a
/// path's own fails that start and no gate.
pub fn load_start(home: &Path, path: Option<&str>) -> Result<StartSettings, String> {
    let doc = load(home)?;
    section(&doc, "gate_sandbox")?;
    start_settings(&doc["gate_sandbox"], path)
}

fn section<'a>(doc: &'a Value, key: &str) -> Result<&'a Map<String, Value>, String> {
    doc.get(key)
        .and_then(Value::as_object)
        .ok_or_else(|| format!("config/home.json has no {key} object"))
}

fn sub<'a>(map: &'a Map<String, Value>, key: &str, what: &str) -> Result<&'a Map<String, Value>, String> {
    map.get(key)
        .and_then(Value::as_object)
        .ok_or_else(|| format!("{what}.{key} must be an object"))
}

fn tools(toolchains: &Map<String, Value>) -> Result<BTreeMap<String, String>, String> {
    let mut out = BTreeMap::new();
    for (name, value) in sub(toolchains, "tools", "toolchains")? {
        if name.starts_with('_') {
            continue;
        }
        match value.as_str() {
            Some(program) if !program.is_empty() && !program.contains(['{', '}']) => {
                out.insert(name.clone(), program.to_string());
            }
            _ => return Err(format!("toolchains.tools.{name} must be a program name or path without braces")),
        }
    }
    Ok(out)
}

/// The installed wheels' directory (driver.driver_wheels), when the home names one: the `{wheels}` placeholder, and a
/// read-only mount of the sandbox. The mount is derived here, not listed in gate_sandbox.home_read: a machine's
/// local.json replaces that list whole, and the commands that name `{wheels}` would lose it (config/wheels.py mounted).
fn add_wheels(doc: &Value, tools: &mut BTreeMap<String, String>, sandbox: &mut Settings) {
    if let Some(dir) = doc.get("driver").and_then(|driver| driver.get("driver_wheels")).and_then(Value::as_str) {
        tools.insert(crate::tools::WHEELS.to_string(), dir.to_string());
        sandbox.home_read.push(crate::tools::account_path(dir).display().to_string());
    }
}

type Profiles = BTreeMap<String, Map<String, Value>>;

/// The profiles of toolchains.languages and of toolchains.chosen_languages; a home without the latter has none there.
fn all_profiles(toolchains: &Map<String, Value>) -> Result<(Profiles, Profiles), String> {
    let chosen = if toolchains.contains_key(CHOSEN) { profiles(toolchains, CHOSEN)? } else { Profiles::new() };
    Ok((profiles(toolchains, "languages")?, chosen))
}

fn profiles(toolchains: &Map<String, Value>, key: &str) -> Result<Profiles, String> {
    let mut out = BTreeMap::new();
    for (lang, value) in sub(toolchains, key, "toolchains")? {
        if lang.starts_with('_') {
            continue;
        }
        let profile = value
            .as_object()
            .ok_or_else(|| format!("toolchains.{key}.{lang} must be an object"))?;
        let kept: Map<String, Value> = profile
            .iter()
            .filter(|(key, _)| !key.starts_with('_') && key.as_str() != "scratch_exclude")
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect();
        out.insert(lang.clone(), kept);
    }
    Ok(out)
}
