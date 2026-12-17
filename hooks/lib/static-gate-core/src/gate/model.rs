//! The data a gate run passes between its steps.

use super::*;

pub(crate) type ChangedLineMap = BTreeMap<String, BTreeSet<usize>>;

#[derive(Clone, Debug)]
pub(crate) struct GateRun {
    pub(crate) findings: Vec<Finding>,
    pub(crate) wmc: BTreeMap<String, usize>,
    pub(crate) class_wmc: BTreeMap<String, Value>,
    pub(crate) limits: Value,
    pub(crate) unmeasured: BTreeMap<String, String>,
    pub(crate) unmeasured_ccn: Option<i64>,
    pub(crate) files: Vec<FileFacts>,
}

pub(crate) struct Evaluation {
    pub(crate) base: String,
    pub(crate) langs: Value,
    pub(crate) changes: BTreeMap<String, BTreeMap<String, BTreeSet<usize>>>,
    pub(crate) texts: BTreeMap<String, String>,
    pub(crate) base_texts: BTreeMap<String, Option<String>>,
    pub(crate) root: PathBuf,
    pub(crate) excludes: Vec<Value>,
    pub(crate) change_order: Vec<ChangedFile>,
    pub(crate) limits: Value,
    pub(crate) unmeasured: BTreeMap<String, String>,
}
