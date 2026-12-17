//! Pure argument parsing and output contract for config-inventory.
//!
//! The caller owns traversal, path resolution, snapshot reads/writes, and process I/O.

use config_inventory_core::{
    by_token, compare, counts_by_category, enforced, flatten, forbidden, snapshot_text, Entries,
};
use serde_json::{Map, Number, Value};
use std::collections::BTreeMap;
use std::path::PathBuf;

const USAGE: &str = "usage: config-inventory.py [-h] [--root ROOT] [--report] [--write-snapshot]\n                           [--allow-new]";
const DESCRIPTION: &str = "Inventory of how ~/.claude reaches its settings.";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CliArgs {
    /// Raw command-line root. The filesystem adapter resolves it before scanning.
    pub root: PathBuf,
    pub report: bool,
    pub write_snapshot: bool,
    pub allow_new: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ParseOutcome {
    Run(CliArgs),
    Help(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ParseError {
    pub stderr: String,
    pub exit_code: i32,
}

/// Parse the inventory options, including argparse-style long-option abbreviations.
/// `default_root` is supplied by the adapter from its homepath implementation.
pub fn parse_args<I, S>(
    argv: I,
    default_root: impl Into<PathBuf>,
) -> Result<ParseOutcome, ParseError>
where
    I: IntoIterator<Item = S>,
    S: Into<String>,
{
    let args: Vec<String> = argv.into_iter().map(Into::into).collect();
    let mut parsed = CliArgs {
        root: default_root.into(),
        report: false,
        write_snapshot: false,
        allow_new: false,
    };
    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        if arg == "-h" || arg == "--help" {
            return Ok(ParseOutcome::Help(help_text()));
        }
        if arg == "--" {
            if i + 1 < args.len() {
                return Err(parse_error(format!(
                    "unrecognized arguments: {}",
                    args[i + 1..].join(" ")
                )));
            }
            break;
        }
        if let Some((option, value)) = arg.split_once('=') {
            let resolved = resolve_option(option).map_err(|error| {
                if error.stderr.contains("unrecognized arguments:") {
                    parse_error(format!("unrecognized arguments: {arg}"))
                } else {
                    error
                }
            })?;
            match resolved {
                OptionName::Root => parsed.root = PathBuf::from(value),
                OptionName::Report => {
                    return Err(parse_error(format!(
                        "argument --report: ignored explicit argument {}",
                        python_repr(value)
                    )))
                }
                OptionName::WriteSnapshot => {
                    return Err(parse_error(format!(
                        "argument --write-snapshot: ignored explicit argument {}",
                        python_repr(value)
                    )))
                }
                OptionName::AllowNew => {
                    return Err(parse_error(format!(
                        "argument --allow-new: ignored explicit argument {}",
                        python_repr(value)
                    )))
                }
                OptionName::Help => {
                    return Err(parse_error(format!(
                        "argument --help: ignored explicit argument {}",
                        python_repr(value)
                    )))
                }
            }
            i += 1;
            continue;
        }
        match resolve_option(arg)? {
            OptionName::Root => {
                let Some(value) = args.get(i + 1) else {
                    return Err(parse_error("argument --root: expected one argument"));
                };
                if value.starts_with('-') && value != "-" && !is_negative_number(value) {
                    return Err(parse_error("argument --root: expected one argument"));
                }
                parsed.root = PathBuf::from(value);
                i += 2;
            }
            OptionName::Report => {
                parsed.report = true;
                i += 1;
            }
            OptionName::WriteSnapshot => {
                parsed.write_snapshot = true;
                i += 1;
            }
            OptionName::AllowNew => {
                parsed.allow_new = true;
                i += 1;
            }
            OptionName::Help => return Ok(ParseOutcome::Help(help_text())),
        }
    }
    Ok(ParseOutcome::Run(parsed))
}

fn python_repr(value: &str) -> String {
    let quote = if value.contains('\'') && !value.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut output = String::new();
    output.push(quote);
    for ch in value.chars() {
        match ch {
            '\\' => output.push_str("\\\\"),
            '\n' => output.push_str("\\n"),
            '\r' => output.push_str("\\r"),
            '\t' => output.push_str("\\t"),
            c if c == quote => {
                output.push('\\');
                output.push(c);
            }
            c if c.is_control() => output.push_str(&format!("\\x{:02x}", c as u32)),
            c => output.push(c),
        }
    }
    output.push(quote);
    output
}

fn is_negative_number(value: &str) -> bool {
    let Some(number) = value.strip_prefix('-') else {
        return false;
    };
    let mut dots = 0;
    let mut digits = 0;
    for ch in number.chars() {
        if ch == '.' {
            dots += 1;
            if dots > 1 {
                return false;
            }
        } else if ch.is_ascii_digit() {
            digits += 1;
        } else {
            return false;
        }
    }
    digits > 0
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum OptionName {
    Root,
    Report,
    WriteSnapshot,
    AllowNew,
    Help,
}

fn resolve_option(option: &str) -> Result<OptionName, ParseError> {
    let names = [
        ("--root", OptionName::Root),
        ("--report", OptionName::Report),
        ("--write-snapshot", OptionName::WriteSnapshot),
        ("--allow-new", OptionName::AllowNew),
        ("--help", OptionName::Help),
    ];
    if let Some((_, value)) = names.iter().find(|(name, _)| *name == option) {
        return Ok(*value);
    }
    if !option.starts_with('-') || option == "-" {
        return Err(parse_error(format!("unrecognized arguments: {option}")));
    }
    let matches: Vec<_> = names
        .iter()
        .filter(|(name, _)| name.starts_with(option))
        .collect();
    match matches.as_slice() {
        [(_, value)] => Ok(*value),
        [] => Err(parse_error(format!("unrecognized arguments: {option}"))),
        _ => Err(parse_error(format!(
            "ambiguous option: {option} could match {}",
            matches
                .iter()
                .map(|(name, _)| *name)
                .collect::<Vec<_>>()
                .join(", ")
        ))),
    }
}

fn parse_error(message: impl AsRef<str>) -> ParseError {
    ParseError {
        stderr: format!(
            "{USAGE}\nconfig-inventory.py: error: {}\n",
            message.as_ref()
        ),
        exit_code: 2,
    }
}

pub fn help_text() -> String {
    format!(
        "{USAGE}\n\n{DESCRIPTION}\n\noptions:\n  -h, --help        show this help message and exit\n  --root ROOT       the ~/.claude tree to scan\n  --report          print every category as JSON, report-only ones too\n  --write-snapshot\n  --allow-new       let --write-snapshot add entries\n"
    )
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CommandResult {
    pub stdout: String,
    pub exit_code: i32,
    /// Present only when the caller should persist this snapshot text.
    pub snapshot_to_write: Option<String>,
}

/// Apply report, forbidden-category and snapshot policy to prepared inventory facts.
/// `forbidden_label` is the displayed path to the path-refs registry.
pub fn evaluate(
    entries: &Entries,
    snapshot: &Entries,
    args: &CliArgs,
    forbidden_categories: &[String],
    forbidden_label: &str,
) -> CommandResult {
    if args.report {
        return CommandResult {
            stdout: report_text(entries),
            exit_code: 0,
            snapshot_to_write: None,
        };
    }

    let current = enforced(entries);
    let banned = forbidden(&current, forbidden_categories);
    if !banned.is_empty() {
        let rows = compare(&banned, &Entries::new()).0;
        let rows: Vec<String> = rows
            .into_iter()
            .map(|row| row[..row.len() - 5].to_owned())
            .collect();
        return CommandResult {
            stdout: format!(
                "refused: categories with no accepted debt ({forbidden_label} forbidden_categories); fix them, --allow-new can't accept them:\n  {}\n",
                rows.join("\n  ")
            ),
            exit_code: 1,
            snapshot_to_write: None,
        };
    }

    let (new, gone) = compare(&current, snapshot);
    if args.write_snapshot {
        if !new.is_empty() && !args.allow_new {
            return CommandResult {
                stdout: format!(
                    "refused: entries the snapshot lacks (fix them, or pass --allow-new with a reason):\n  {}\n",
                    new.join("\n  ")
                ),
                exit_code: 1,
                snapshot_to_write: None,
            };
        }
        return CommandResult {
            stdout: format!(
                "snapshot written: {} entries ({} added, {} removed)\n",
                flatten(&current).len(),
                new.len(),
                gone.len()
            ),
            exit_code: 0,
            snapshot_to_write: Some(snapshot_text(&current)),
        };
    }

    let mut stdout = String::new();
    append_diff(&mut stdout, "new (not in the snapshot)", &new);
    append_diff(&mut stdout, "gone (rerun with --write-snapshot)", &gone);
    append_summary(&mut stdout, entries, &current);
    CommandResult {
        stdout,
        exit_code: if new.is_empty() && gone.is_empty() {
            0
        } else {
            1
        },
        snapshot_to_write: None,
    }
}

pub fn report_text(entries: &Entries) -> String {
    let mut root = Map::new();
    for (category, files) in entries {
        let mut file_map = Map::new();
        for (file, tokens) in files {
            let mut token_map = Map::new();
            for (token, count) in tokens {
                token_map.insert(token.clone(), Value::Number(Number::from(*count)));
            }
            file_map.insert(file.clone(), Value::Object(token_map));
        }
        root.insert(category.clone(), Value::Object(file_map));
    }
    let mut output = String::new();
    write_pretty(&Value::Object(root), 0, &mut output);
    output.push('\n');
    output
}

fn write_pretty(value: &Value, depth: usize, out: &mut String) {
    match value {
        Value::Object(map) if !map.is_empty() => {
            out.push('{');
            for (index, (key, value)) in map.iter().enumerate() {
                out.push('\n');
                out.extend(std::iter::repeat_n(' ', depth + 1));
                out.push_str(
                    &serde_json::to_string(key).expect("string JSON encoding cannot fail"),
                );
                out.push_str(": ");
                write_pretty(value, depth + 1, out);
                if index + 1 != map.len() {
                    out.push(',');
                }
            }
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', depth));
            out.push('}');
        }
        Value::Array(items) if !items.is_empty() => {
            out.push('[');
            for (index, value) in items.iter().enumerate() {
                out.push('\n');
                out.extend(std::iter::repeat_n(' ', depth + 1));
                write_pretty(value, depth + 1, out);
                if index + 1 != items.len() {
                    out.push(',');
                }
            }
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', depth));
            out.push(']');
        }
        _ => out.push_str(&serde_json::to_string(value).expect("JSON value encoding cannot fail")),
    }
}

fn append_diff(out: &mut String, title: &str, rows: &[String]) {
    if !rows.is_empty() {
        out.push_str(title);
        out.push_str(":\n");
        for row in rows {
            out.push_str("  ");
            out.push_str(row);
            out.push('\n');
        }
    }
}

fn append_summary(out: &mut String, entries: &Entries, current: &Entries) {
    let empty = BTreeMap::new();
    let totals = counts_by_category(current);
    out.push_str("totals: ");
    out.push_str(&count_map_text(&totals));
    out.push('\n');
    out.push_str("references checked: ");
    out.push_str(&count_map_text(&by_token(
        entries.get("ref_checked").unwrap_or(&empty),
    )));
    out.push('\n');
    out.push_str("references not checked (--report: ref_unchecked): ");
    out.push_str(&count_map_text(&by_token(
        entries.get("ref_unchecked").unwrap_or(&empty),
    )));
    out.push('\n');
    if let Some(skipped) = entries.get("ref_skipped") {
        for (name, reasons) in skipped {
            for (reason, count) in reasons {
                for _ in 0..*count {
                    out.push_str(&format!("skipped: {name} {reason}\n"));
                }
            }
        }
    }
}

fn count_map_text(counts: &BTreeMap<String, u64>) -> String {
    let mut out = String::from("{");
    for (index, (key, count)) in counts.iter().enumerate() {
        if index != 0 {
            out.push_str(", ");
        }
        out.push_str(&serde_json::to_string(key).expect("string JSON encoding cannot fail"));
        out.push_str(": ");
        out.push_str(&count.to_string());
    }
    out.push('}');
    out
}
