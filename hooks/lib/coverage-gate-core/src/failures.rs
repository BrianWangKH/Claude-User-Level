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

/// The last lines of `output` for the message of a run that gave no result, in at most `limit` characters all told:
/// the lines, the newlines between them and the "... N earlier line(s) left out" line in front when lines are left out.
/// Blank lines at the end are dropped first, so they never push the last words out. When not even the last line fits,
/// its last characters are kept after "..."; when not even the notice fits, only the last `limit` characters of the
/// last line. Output with no line that is not blank gives "".
pub fn tail(output: &str, limit: usize) -> String {
    let mut lines: Vec<&str> = output.lines().collect();
    while lines.last().is_some_and(|line| line.trim().is_empty()) {
        lines.pop();
    }
    let Some(last) = lines.last() else { return String::new() };
    let total = lines.len();
    match kept_count(&lines, limit) {
        Some(count) => with_notice(total - count, lines[total - count..].join("\n")),
        None => {
            let room = limit.saturating_sub(notice_size(total - 1) + ELLIPSIS.len());
            if room == 0 {
                return last_chars(last, limit);
            }
            with_notice(total - 1, format!("{ELLIPSIS}{}", last_chars(last, room)))
        }
    }
}

/// The most lines from the end of `lines` whose text (with the newlines between them), plus the notice of the lines
/// left out, fits in `limit`; None when not even the last line does. One pass from the end with a running size: the
/// text only grows, so the pass stops at the first count whose text alone is over the limit. The notice shrinks as more
/// lines are kept and is gone when all are, so a larger count can fit after a smaller one did not: every count up to
/// that stop is tried.
fn kept_count(lines: &[&str], limit: usize) -> Option<usize> {
    let total = lines.len();
    let mut text = 0;
    let mut kept = None;
    for (index, line) in lines.iter().rev().enumerate() {
        let count = index + 1;
        text += line.chars().count() + usize::from(count > 1);
        if text > limit {
            break;
        }
        if text + notice_size(total - count) <= limit {
            kept = Some(count);
        }
    }
    kept
}

const ELLIPSIS: &str = "...";

fn notice(left_out: usize) -> String {
    format!("{ELLIPSIS} {left_out} earlier line(s) left out")
}

/// The characters the notice of `left_out` lines takes with its newline; 0 when none is left out.
fn notice_size(left_out: usize) -> usize {
    if left_out == 0 { 0 } else { notice(left_out).chars().count() + 1 }
}

fn with_notice(left_out: usize, text: String) -> String {
    if left_out == 0 { text } else { format!("{}\n{text}", notice(left_out)) }
}

fn last_chars(line: &str, count: usize) -> String {
    let skip = line.chars().count().saturating_sub(count);
    line.chars().skip(skip).collect()
}

/// Group 1 of a match (the whole match for a pattern without a group), "" when that group did not take part (re.findall).
fn group<'a>(caps: &regex::Captures<'a>) -> &'a str {
    let index = if caps.len() > 1 { 1 } else { 0 };
    caps.get(index).map_or("", |m| m.as_str())
}

fn compile(pattern: &str, key: &str) -> Result<Regex, String> {
    Regex::new(pattern).map_err(|error| format!("{key} is not a regular expression: {error}"))
}
