//! Exit codes a gate judges by: the codes that mean pass and the codes that mean block.

/// A tool's exit codes. Any code in neither list is an error at the gate.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ExitCodes {
    pub pass: Vec<i32>,
    pub block: Vec<i32>,
}

impl ExitCodes {
    /// Both lists must be non-empty and disjoint; `gate` names the gate in the error.
    ///
    /// # Errors
    ///
    /// Returns an error naming `gate` when either list is empty, or when a code is in both lists.
    pub fn checked(gate: &str, pass: Vec<i32>, block: Vec<i32>) -> Result<ExitCodes, String> {
        if pass.is_empty() || block.is_empty() {
            return Err(format!("{gate}: pass and block must both be non-empty"));
        }
        if pass.iter().any(|code| block.contains(code)) {
            return Err(format!("{gate}: pass and block overlap"));
        }
        Ok(ExitCodes { pass, block })
    }
}
