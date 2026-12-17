//! Shared complexity analysis for the native gates. File analysis uses syntax trees for Python,
//! Go, TypeScript and Rust. The profile-driven analyzer supports other languages and the generic oracle.

use regex::Regex;
use serde_json::Value;
use std::{error::Error, fmt};

mod analyze;
mod blocks;
mod counter;
mod header;
mod interp;
mod lines;
mod mask;
#[cfg(test)]
mod tests;

pub use analyze::{analyze, analyze_file};
pub use blocks::bracket_delta;
pub use header::header_name_end;
pub use lines::splitlines;
pub use mask::{mask, py_isspace, string_spans};

use blocks::*;
use counter::*;
use header::*;
use interp::*;
use mask::*;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ComplexityError(pub String);
impl fmt::Display for ComplexityError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}
impl Error for ComplexityError {}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FunctionInfo {
    pub name: String,
    pub start_line: usize,
    pub end_line: usize,
    pub header_line: String,
    pub name_end_column: usize,
    /// Parser-provided parameter count for syntax-aware analyses; generic profiles use None.
    pub parameter_count: Option<usize>,
    pub own_lines: Vec<usize>,
    pub ccn: usize,
    pub owner: Option<String>,
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ClassInfo {
    pub name: String,
    pub start_line: usize,
    pub end_line: usize,
    pub method_count: usize,
    pub wmc: usize,
}
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Analysis {
    pub functions: Vec<FunctionInfo>,
    pub classes: Vec<ClassInfo>,
}

fn err(msg: impl Into<String>) -> ComplexityError {
    ComplexityError(msg.into())
}
fn getstr<'a>(p: &'a Value, k: &str) -> Option<&'a str> {
    p.get(k)?.as_str()
}
fn strings(p: &Value, k: &str) -> Vec<String> {
    p.get(k)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}
fn rx(s: &str) -> Result<Regex, ComplexityError> {
    Regex::new(s).map_err(|e| err(format!("invalid profile regex {s:?}: {e}")))
}
fn is_ts(p: &Value) -> bool {
    p.get("regex_literal_prev").is_some() || p.get("type_brace_prev").is_some()
}
fn chars(s: &str) -> Vec<char> {
    s.chars().collect()
}

fn starts(c: &[char], at: usize, s: &str) -> bool {
    s.chars()
        .enumerate()
        .all(|(offset, ch)| c.get(at + offset) == Some(&ch))
}
fn blank(out: &mut [char], i: usize) {
    if out[i] != '\n' {
        out[i] = ' ';
    }
}
