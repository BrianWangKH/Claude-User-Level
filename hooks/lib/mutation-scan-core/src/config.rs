//! The home values the plan reads: the syntax profiles (hooks/lib/qg_langs.json) and quality.mutation_max
//! (config/home.json with config/local.json laid over it, gate-runner-core's config_merge), with the repo's limits
//! (.claude/quality-gates.json) laid over that as qg_common.py line 275 does.

use crate::input::read_json;
use gate_runner_core::config_merge;
use gate_runner_core::config_values;
use serde_json::{Map, Value};
use std::path::Path;

/// The home's syntax profiles, by language; an entry that is not an object is left out (it is not a profile).
pub fn profiles(home: &Path) -> Result<Map<String, Value>, String> {
    let value = read_json(&home.join(LANGS_FILE))?;
    let all = value
        .as_object()
        .ok_or_else(|| format!("{LANGS_FILE} must be an object of profiles"))?;
    Ok(all.iter().filter(|(_, profile)| profile.is_object()).map(|(lang, profile)| (lang.clone(), profile.clone())).collect())
}

/// quality.mutation_max of the home, overridden by the repo's limits.mutation_max when it sets one.
pub fn mutation_max(home: &Path, repo: &Path) -> Result<usize, String> {
    let home_config = config_merge::load(home)?;
    let mut value = home_config
        .get("quality")
        .and_then(|quality| quality.get(KEY))
        .cloned()
        .ok_or_else(|| format!("{HOME_CONFIG} has no quality.{KEY}"))?;
    let mut path = format!("quality.{KEY}");
    let repo_file = repo.join(REPO_CONFIG);
    if repo_file.is_file() {
        let repo_config = read_json(&repo_file)?;
        if let Some(over) = repo_config.get("limits").and_then(|limits| limits.get(KEY)) {
            value = over.clone();
            path = format!("limits.{KEY}");
        }
    }
    let whole = config_values::as_whole(&value, &path, 0, None)?;
    usize::try_from(whole).map_err(|_| format!("{path} is too large"))
}

/// The limits of the `run` job, from quality in config/home.json with config/local.json over it.
#[derive(Clone, Debug, PartialEq)]
pub struct RunLimits {
    /// quality.mutation_timeout_factor: the baseline's seconds times this (positive).
    pub timeout_factor: f64,
    /// quality.mutation_timeout_min_extra_seconds: added to the baseline's seconds (0 or more).
    pub timeout_min_extra_seconds: f64,
    /// quality.mutation_parallel_max: the most mutants run at the same time (1 or more).
    pub parallel_max: u64,
}

/// The run limits of the home (config_merge's load: local.json over home.json).
pub fn run_limits(home: &Path) -> Result<RunLimits, String> {
    let doc = config_merge::load(home)?;
    let quality = doc
        .get("quality")
        .and_then(Value::as_object)
        .ok_or_else(|| format!("{HOME_CONFIG} has no quality object"))?;
    Ok(RunLimits {
        timeout_factor: quality_number(quality, "mutation_timeout_factor", |n| n > 0.0, "a number above 0")?,
        timeout_min_extra_seconds: quality_number(quality, "mutation_timeout_min_extra_seconds", |n| n >= 0.0, "a number of 0 or more")?,
        parallel_max: config_values::whole(quality, "quality.mutation_parallel_max", 1, None)?,
    })
}

fn quality_number(quality: &Map<String, Value>, key: &str, ok: fn(f64) -> bool, want: &str) -> Result<f64, String> {
    quality
        .get(key)
        .and_then(Value::as_f64)
        .filter(|n| n.is_finite() && ok(*n))
        .ok_or_else(|| format!("quality.{key} must be {want}"))
}

const LANGS_FILE: &str = "hooks/lib/qg_langs.json";
const HOME_CONFIG: &str = "config/home.json";
const REPO_CONFIG: &str = ".claude/quality-gates.json";
const KEY: &str = "mutation_max";
