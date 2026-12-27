//! Profile-driven static analysis for the quality gates: the rule run over a checkout's changed files, for
//! lint-gate's `own` (`install`, then `check_rules`), and the same diff base for a caller that compares findings with the
//! base itself (`change_base`, lint-gate's `ruff`).

use regex::Regex;
use serde_json::{json, Map, Value};
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Instant;

use crate::static_rules::{
    evaluate_duplicates, evaluate_shapes_with_reader, ChangedFile, CorpusFile, FileFacts, Finding,
    RuleContext, RuleError, StaticFindings,
};

mod base;
mod baseline;
mod commands;
mod consts;
mod corpus;
mod diff;
mod entry;
mod error;
mod evaluate;
mod facts;
mod git;
mod guard;
mod host;
mod languages;
mod limits;
mod model;
mod paths;
mod placeholders;
mod rules;
mod settings;
mod tools;

pub use baseline::{change_base, BaseFile, ChangeBase, Hunk, LineMap};
pub use entry::check_rules;
pub use host::{install, Host};

use base::*;
use commands::*;
use consts::*;
use corpus::*;
use diff::*;
use error::*;
use evaluate::*;
use facts::*;
use git::*;
use guard::attach_guarded;
use host::*;
use languages::*;
use limits::*;
use model::*;
use paths::*;
use placeholders::*;
use rules::*;
use settings::*;
use tools::*;
