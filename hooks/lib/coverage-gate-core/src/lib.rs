//! Coverage gate logic: a port of qg_common.measureCoverage (the coverage command of one language, its verdict by exit
//! code, and its report parsed into {repo-relative path: {line: hits}}). Pure decisions are in the modules; the process
//! runs through the shared runner (gate-runner-core), and the report parsers are in `coverage`.

pub mod config;
pub mod coverage;
pub mod failures;
pub mod paths;
pub mod placeholders;
pub mod profile;
pub mod report;
pub mod run;
pub mod text;
pub mod tools;

pub use config::{load_start, HomeConfig};
pub use coverage::Coverage;
pub use gate_runner_core::{home, ledger, runner, sandbox, seccomp};
pub use report::{normalized_json, Report, Status};
pub use run::{measure, measure_on, Machine, Measured, Request};
pub use gate_runner_core::runner::{ProcessRunner, Runner};
