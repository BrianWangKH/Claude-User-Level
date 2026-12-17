//! Pure decisions of the CRAP quality gate: plain data in,
//! plain data out. No process, git, file or state access; the caller reads the inputs and runs the commands.

pub use coverage_gate_core::coverage;
pub mod judge;
pub mod red;
pub mod text;
