//! Shared runner for gate crates: a tool runs with no shell, in its own process group, with a
//! cleared environment, an optional deadline for the call and bounded output reads when timed; its exit code and
//! parsed findings become one report (pass / block / error). Nothing here knows any one tool.

pub mod config_merge;
pub mod config_values;
pub mod exit;
pub mod home;
pub mod ledger;
pub mod report;
pub mod runner;
pub mod sandbox;
pub mod bwrap_status;
pub mod seccomp;
pub mod validate;

pub use exit::ExitCodes;
