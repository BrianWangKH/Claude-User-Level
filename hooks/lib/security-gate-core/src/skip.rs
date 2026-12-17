//! The skip: a scan that did not run because something it needs is not installed. An engine (a tool), rules (semgrep's
//! rule paths, gitleaks' rules file) or a database (an offline store, or a list in one) whose setting is empty or names
//! nothing is skipped with a warning. The warning names the item and what was not scanned, and a scan that needs
//! several missing items lists each of them. Only "not installed" is a skip: a present item that is broken, a tool that
//! ran and failed, and a store that is stale against its limit stay errors (or blocks), and so does a config value that
//! is not usable.
//!
//! The probes read only the filesystem: the setting names and the warning texts are in the `security_gate` config
//! section (`skip_messages`, `skip_checks`, `skipped_exit_codes`).

use crate::config::Config;
use crate::Outcome;
use serde_json::{json, Value};

/// A scan that did not run. `warnings` has one line per item that was not scanned; `exit_code` is
/// `security_gate.skipped_exit_codes` (one code, not a pass, block or error code of any gate).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Skip {
    pub gate: String,
    pub warnings: Vec<String>,
    pub exit_code: i32,
}

impl Skip {
    /// The JSON of a skipped run: status `skipped`, no findings, no problems, one warning per item not scanned.
    #[must_use]
    pub fn to_json(&self) -> Value {
        json!({
            "gate": self.gate,
            "status": "skipped",
            "findings": [],
            "problems": [],
            "warnings": self.warnings,
        })
    }
}

/// The items a run needs that are not installed: one (kind, item) each. `kind` is a key of `security_gate.skip_messages`
/// (`engine`, `rules` or `database`); `item` names the setting or the path the warning shows.
pub type Missing = Vec<(&'static str, String)>;

/// The skip of `gate` when `missing` holds anything (one warning per distinct item, in order), else None.
#[must_use]
pub fn for_missing(config: &Config, gate: &str, missing: &Missing) -> Option<Outcome> {
    if missing.is_empty() {
        return None;
    }
    let mut warnings: Vec<String> = Vec::new();
    for (kind, item) in missing {
        let warning = config.skip_warning(kind, gate, item);
        if !warnings.contains(&warning) {
            warnings.push(warning);
        }
    }
    Some(Outcome::Skipped(Skip {
        gate: gate.to_string(),
        warnings,
        exit_code: config.skipped_exit_code(),
    }))
}
