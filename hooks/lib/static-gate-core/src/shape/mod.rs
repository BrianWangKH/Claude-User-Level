//! Function and class shape metrics plus the diff-only ratchet: lines, parameters and nesting per function (the
//! languages the lint gate's own check covers, from the profile's `own_rules`), CCN per function and WMC per class.

use crate::{
    complexity,
    static_rules::{Finding, RuleError},
};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

mod findings;
mod limits;
mod measure;
mod nesting;

pub use findings::{analyse_file_for_language, FileAnalysis, FunctionFact};
pub use limits::{limits_for, limits_for_override, ShapeLimits};

use measure::*;

const DUP_LIMITS: [(&str, u64, Option<u64>); 3] = [
    ("dup_window_lines", 2, None),
    ("dup_common_pct", 1, Some(100)),
    ("dup_common_min_files_count", 1, None),
];
