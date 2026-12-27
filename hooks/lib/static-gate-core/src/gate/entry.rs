//! The check run for a caller that reports the findings itself (lint-gate's `own`).

use super::*;
use crate::static_rules::Finding;

/// Why a run stopped before it could report: a refusal (the directory, the checkout or the config) or a run cut short.
pub(crate) enum Stop {
    Refused(String),
    Unchecked { reason: &'static str, error: String },
}

fn refused(error: Error) -> Stop {
    Stop::Refused(error.to_string())
}

/// The check steps from the directory to the findings. `Ok(None)` when nothing is to be checked. The facts file,
/// when one is asked for, is written in both cases (empty when nothing is checked).
fn run_checks(
    directory_arg: &str,
    facts: Option<&str>,
) -> std::result::Result<Option<GateRun>, Stop> {
    let directory = PathBuf::from(directory_arg);
    if !directory.is_dir() {
        return Err(Stop::Refused(format!("{directory_arg}: not a directory")));
    }
    let root = check_root(&directory)
        .map_err(|_| Stop::Refused(format!("{directory_arg}: not a git checkout")))?;
    let home = home_root().map_err(refused)?;
    let (quality, _) = settings(&home, "quality").map_err(refused)?;
    quality
        .as_object()
        .ok_or_else(|| refused(Error::Config("quality must be a JSON object".into())))?;
    let deadline = None;
    let mut evaluation = match evaluate(&root, &quality, deadline) {
        Ok(Some(e)) => e,
        Ok(None) => {
            if let Some(path) = facts {
                write_facts(path, &[]).map_err(refused)?;
            }
            return Ok(None);
        }
        Err(Error::Deadline) => {
            return Err(Stop::Unchecked {
                reason: "the check didn't finish",
                error: "the static check was interrupted".into(),
            })
        }
        Err(error) => {
            return Err(Stop::Unchecked {
                reason: "config problem",
                error: error.to_string(),
            })
        }
    };
    let mut run = match evaluate_rules(&mut evaluation, deadline) {
        Ok(run) => run,
        Err(Error::RunCut) | Err(Error::Deadline) => {
            return Err(Stop::Unchecked {
                reason: "the check didn't finish",
                error: "the static check was interrupted".into(),
            })
        }
        Err(error) => {
            return Err(Stop::Unchecked {
                reason: "the check didn't finish",
                error: error.to_string(),
            })
        }
    };
    if let Some(path) = facts {
        save_facts(path, &mut run, &evaluation)?;
    }
    Ok(Some(run))
}

/// The facts file of a run: each analysed file's exclusion markers and guard mark, then the write.
fn save_facts(path: &str, run: &mut GateRun, evaluation: &Evaluation) -> std::result::Result<(), Stop> {
    attach_marked_lines(run, evaluation).map_err(|error| Stop::Unchecked {
        reason: "the exclusion markers didn't finish",
        error,
    })?;
    attach_guarded(run, evaluation).map_err(|error| Stop::Unchecked {
        reason: "guard file problem",
        error,
    })?;
    write_facts(path, &run.files).map_err(refused)
}

/// The check for a caller that reports the findings itself (lint-gate's `own`): the CCN, WMC and duplicate rules, the
/// exclusion markers, and the per-language rules each profile's `own_rules` lists, in the order the rules produce them
/// (none when nothing is to be checked). A refusal or a run
/// cut short is an `Err` with its reason. The facts file is written when `facts` is given.
pub fn check_rules(
    directory: &str,
    facts: Option<&str>,
) -> std::result::Result<Vec<Finding>, String> {
    match run_checks(directory, facts) {
        Ok(None) => Ok(Vec::new()),
        Ok(Some(run)) => Ok(run.findings),
        Err(Stop::Refused(message)) => Err(message),
        Err(Stop::Unchecked { reason, error }) => Err(format!("{reason}: {error}")),
    }
}
