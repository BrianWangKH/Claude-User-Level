//! The failed tests of a red run, for the block message (qg_common.failedTests and failureListing of the Python gates).
//! The names come from the language's failed_test_pattern (group 1 of every match, over the run's whole output); the count
//! from failed_count_pattern (the numbers on the last line that matches, added up). The listing says whether the list is
//! whole: only when the runner's own count agrees with the names found. A pattern that is not a regular expression is an
//! error, never a partial list.

use regex::Regex;

/// The names a run's output names, in order, and the runner's count of failures (None without a count pattern or a line
/// it matches).
#[derive(Debug, PartialEq, Eq)]
pub struct Failed {
    pub names: Vec<String>,
    pub counted: Option<u64>,
}

/// Reads the failed tests of `output` with the two patterns (None: the language has none).
pub fn failed_tests(output: &str, name_pattern: Option<&str>, count_pattern: Option<&str>) -> Result<Failed, String> {
    let names = match name_pattern {
        Some(pattern) => {
            let regex = compile(&format!("(?m){pattern}"), "failed_test_pattern")?;
            regex.captures_iter(output).map(|caps| group(&caps).to_string()).collect()
        }
        None => Vec::new(),
    };
    let counted = match count_pattern {
        Some(pattern) => {
            let regex = compile(pattern, "failed_count_pattern")?;
            let mut last = None;
            for line in output.lines() {
                let numbers: Vec<u64> = regex
                    .captures_iter(line)
                    .map(|caps| group(&caps).parse::<u64>().unwrap_or(u64::MAX))
                    .collect();
                if !numbers.is_empty() {
                    last = Some(numbers);
                }
            }
            last.map(|numbers| numbers.iter().fold(0u64, |sum, n| sum.saturating_add(*n)))
        }
        None => None,
    };
    Ok(Failed { names, counted })
}

/// The message text of a red run's failures: a first line saying how many there are and whether the list is whole,
/// then the names, up to `limit` characters (the rest counted). Names that cannot be read are said so.
pub fn listing(failed: &Failed, limit: usize) -> String {
    if failed.names.is_empty() {
        return "the failed test names can't be read from the output".to_string();
    }
    let count = failed.names.len();
    let head = match failed.counted {
        None => format!(
            "{count} failed test name(s) found; the output gives no count to check them against (the list may be incomplete)"
        ),
        Some(counted) if counted != count as u64 => {
            format!("the output counts {counted} failure(s) but names {count} (the list is incomplete)")
        }
        Some(counted) => format!("all {counted} failed test(s)"),
    };
    format!("{head}:\n{}", truncate(&failed.names, limit))
}

/// Joins the lines until the character limit, then says how many were left out (qg_common.truncate).
fn truncate(lines: &[String], limit: usize) -> String {
    let mut out = Vec::new();
    let mut used = 0;
    for (index, line) in lines.iter().enumerate() {
        let size = line.chars().count() + 1;
        if used + size > limit {
            out.push(format!("... and {} more", lines.len() - index));
            break;
        }
        out.push(line.clone());
        used += size;
    }
    out.join("\n")
}

/// Group 1 of a match (the whole match for a pattern without a group), "" when that group did not take part (re.findall).
fn group<'a>(caps: &regex::Captures<'a>) -> &'a str {
    let index = if caps.len() > 1 { 1 } else { 0 };
    caps.get(index).map_or("", |m| m.as_str())
}

fn compile(pattern: &str, key: &str) -> Result<Regex, String> {
    Regex::new(pattern).map_err(|error| format!("{key} is not a regular expression: {error}"))
}
