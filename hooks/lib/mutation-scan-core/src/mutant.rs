//! The mutant record of the plan and the edit of one line before it is placed in its file (qg_mutate's dicts).

use serde_json::{json, Value};

/// One text mutant of one line of one file; the fields are the plan's output fields.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Mutant {
    pub file: String,
    pub line: usize,
    pub priority: u8,
    pub op: String,
    pub original: String,
    pub mutated: String,
}

impl Mutant {
    /// One entry of a plan's `mutants` list (the fields to_json writes). A missing or mistyped field is an error.
    pub fn from_json(value: &Value) -> Result<Mutant, String> {
        let text = |key: &str| {
            value
                .get(key)
                .and_then(Value::as_str)
                .map(str::to_string)
                .ok_or_else(|| format!("{key} must be a string"))
        };
        let file = text("file")?;
        crate::input::checked_relative(&file)?;
        let line = value
            .get("line")
            .and_then(Value::as_u64)
            .and_then(|n| usize::try_from(n).ok())
            .filter(|n| *n >= 1)
            .ok_or("line must be a whole number of 1 or more")?;
        let priority = value
            .get("priority")
            .and_then(Value::as_u64)
            .and_then(|n| u8::try_from(n).ok())
            .ok_or("priority must be a whole number from 0 to 255")?;
        Ok(Mutant {
            file,
            line,
            priority,
            op: text("op")?,
            original: text("original")?,
            mutated: text("mutated")?,
        })
    }

    pub fn to_json(&self) -> Value {
        json!({
            "file": self.file,
            "line": self.line,
            "priority": self.priority,
            "op": self.op,
            "original": self.original,
            "mutated": self.mutated,
        })
    }
}

/// A mutation of one line: (priority, op, mutated line) of qg_mutate.lineMutants, before the file and line are added.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Edit {
    pub priority: u8,
    pub op: String,
    pub mutated: String,
}
