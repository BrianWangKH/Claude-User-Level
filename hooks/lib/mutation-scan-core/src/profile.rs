//! One language's syntax profile as the mutator reads it (qg_mutate.lineMutants, qg_langs.json keys bool_swap,
//! negation, delete_with, block_open, literals, comparison_spaced). The profile is the home's qg_langs.json entry as
//! it is: a repo's languages.<lang> does not lay over it for mutation.
//! Every pattern is compiled once here, so a bad profile is an error before any line is mutated.

use crate::pattern::Pattern;
use regex::Regex;
use serde_json::{Map, Value};

/// qg_mutate.lineMutants' NO_DELETE_START: a statement that may not be replaced by the profile's delete_with.
const NO_DELETE_START: &str = r"^(def|async def|class|func|if|elif|else|for|while|try|except|finally|with|match|case|default|switch|select|@|\}|\)|\]|pass$|\.\.\.$)";

/// Sentinel for an absent block_open (Python `profile.get("block_open") or "\0"`): matches only a NUL at the end.
const NO_BLOCK_OPEN: &str = "\0";

/// One substitution rule: every match of `pattern` on the masked line is replaced by `new` in the raw line.
pub struct Rewrite {
    pub pattern: Pattern,
    pub new: String,
    pub priority: u8,
    /// The mutant's op text.
    pub label: String,
}

pub struct Profile {
    /// The profile object as loaded, for the masking (complexity::mask).
    pub value: Value,
    pub comparison_spaced: bool,
    /// bool_swap, both directions of each pair (priority 1).
    pub bool_swaps: Vec<Rewrite>,
    /// negation: the matches are dropped (priority 1).
    pub negation: Option<Pattern>,
    pub delete_with: String,
    pub block_open: String,
    pub no_delete_start: Regex,
    /// literals, both directions of each pair, whole words (priority 3).
    pub literal_swaps: Vec<Rewrite>,
    /// " + " and " - " (priority 4).
    pub arithmetic: Vec<Rewrite>,
}

impl Profile {
    pub fn from_value(value: &Value) -> Result<Profile, String> {
        let map = value.as_object().ok_or("the syntax profile is not an object")?;
        let negation = match text(map, "negation")? {
            Some(source) => Some(Pattern::new(&source)?),
            None => None,
        };
        let arithmetic = [(" + ", " - "), (" - ", " + ")]
            .iter()
            .map(|(old, new)| {
                Ok(Rewrite {
                    pattern: Pattern::literal(old, false)?,
                    new: new.to_string(),
                    priority: 4,
                    label: format!("{} -> {}", old.trim(), new.trim()),
                })
            })
            .collect::<Result<Vec<Rewrite>, String>>()?;
        Ok(Profile {
            value: value.clone(),
            comparison_spaced: map.get("comparison_spaced").is_some_and(truthy),
            bool_swaps: rewrites(map, "bool_swap", 1, true)?,
            negation,
            delete_with: text(map, "delete_with")?.unwrap_or_default(),
            block_open: text(map, "block_open")?
                .filter(|open| !open.is_empty())
                .unwrap_or_else(|| NO_BLOCK_OPEN.to_string()),
            no_delete_start: Regex::new(NO_DELETE_START).map_err(|e| format!("NO_DELETE_START ({e})"))?,
            literal_swaps: rewrites(map, "literals", 3, false)?,
            arithmetic,
        })
    }
}

/// The string under `key`; None when it is absent, null or empty (Python `profile.get(key)` falsy, and `or` defaults).
fn text(map: &Map<String, Value>, key: &str) -> Result<Option<String>, String> {
    match map.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) if s.is_empty() => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(format!("profile key {key} must be a string")),
    }
}

/// Python truthiness of a profile value (only comparison_spaced is read this way).
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::String(s) => !s.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(entries) => !entries.is_empty(),
        Value::Number(n) => n.as_f64().is_some_and(|x| x != 0.0),
    }
}

/// The pairs under `key` (a list of two-string lists), each expanded to its two directions in order. With
/// `alpha_words` (bool_swap) an alphabetic operand matches as a whole word, as qg_mutate's `old.isalpha()` gives it
/// `\b`; otherwise (literals) every operand matches as a whole word.
fn rewrites(map: &Map<String, Value>, key: &str, priority: u8, alpha_words: bool) -> Result<Vec<Rewrite>, String> {
    let Some(pairs) = map.get(key).filter(|v| !v.is_null()) else {
        return Ok(Vec::new());
    };
    let items = pairs.as_array().ok_or_else(|| format!("profile key {key} must be a list of pairs"))?;
    let mut out = Vec::new();
    for item in items {
        let pair: Vec<&str> = item
            .as_array()
            .filter(|p| p.len() == 2)
            .and_then(|p| p.iter().map(Value::as_str).collect::<Option<Vec<&str>>>())
            .ok_or_else(|| format!("profile key {key} must hold pairs of strings"))?;
        for (old, new) in [(pair[0], pair[1]), (pair[1], pair[0])] {
            let word = !alpha_words || (!old.is_empty() && old.chars().all(char::is_alphabetic));
            out.push(Rewrite {
                pattern: Pattern::literal(old, word)?,
                new: new.to_string(),
                priority,
                label: format!("{old} -> {new}"),
            });
        }
    }
    Ok(out)
}
