//! The host's text inputs of the suite ledger: `MemTotal` and `MemAvailable` of /proc/meminfo (memTotalKb,
//! memAvailableKb, readMeminfo) and the CPUs this process may use (cpuCount, from the affinity list).

use std::fs;
use std::path::Path;

/// The meminfo file a ledger reads when none is given (`suite_ledger`'s MEMINFO).
pub const MEMINFO: &str = "/proc/meminfo";

/// `MemTotal` in kB from the text of /proc/meminfo (memTotalKb).
///
/// # Errors
///
/// Returns an error when the text has no `MemTotal:` line, or that line is not exactly one number then `kB`.
pub fn mem_total_kb(text: &str) -> Result<u64, String> {
    meminfo_kb(text, "MemTotal:")
}

/// `MemAvailable` in kB from the text of /proc/meminfo (memAvailableKb).
///
/// # Errors
///
/// Returns an error when the text has no `MemAvailable:` line, or that line is not exactly one number then `kB`.
pub fn mem_available_kb(text: &str) -> Result<u64, String> {
    meminfo_kb(text, "MemAvailable:")
}

/// (`MemTotal`, `MemAvailable`) of a meminfo file (readMeminfo).
///
/// # Errors
///
/// Returns an error when the file can't be read, or when either value is missing or malformed (see [`mem_total_kb`]
/// and [`mem_available_kb`]).
pub fn read_meminfo(path: &Path) -> Result<(u64, u64), String> {
    let text = fs::read_to_string(path).map_err(|error| format!("{}: {error}", path.display()))?;
    Ok((mem_total_kb(&text)?, mem_available_kb(&text)?))
}

/// The kB value of the first line starting with `key`: exactly one number then "kB". Anything else is malformed.
fn meminfo_kb(text: &str, key: &str) -> Result<u64, String> {
    let line = text.lines().find(|line| line.starts_with(key)).ok_or_else(|| format!("no {key} line"))?;
    let malformed = || format!("malformed line {line:?}");
    match line[key.len()..].split_whitespace().collect::<Vec<_>>().as_slice() {
        [value, "kB"] if value.bytes().all(|b| b.is_ascii_digit()) && !value.is_empty() => {
            value.parse::<u64>().map_err(|_| malformed())
        }
        _ => Err(malformed()),
    }
}

/// The CPUs this process may use (cpuCount): the count in `Cpus_allowed_list` of /proc/self/status.
///
/// # Errors
///
/// Returns an error when /proc/self/status can't be read, has no `Cpus_allowed_list` line, or its list is malformed
/// (see [`cpu_list_count`]).
pub fn cpu_count() -> Result<u64, String> {
    let text = fs::read_to_string("/proc/self/status").map_err(|error| format!("/proc/self/status: {error}"))?;
    let list = text
        .lines()
        .find_map(|line| line.strip_prefix("Cpus_allowed_list:"))
        .ok_or("no Cpus_allowed_list line in /proc/self/status")?;
    cpu_list_count(list)
}

/// The number of CPUs in a kernel CPU list such as "0-3,5,7-8" (7). Refused when empty or a range runs backwards.
///
/// # Errors
///
/// Returns an error when a part of the list is not a number or range, a range runs backwards, or the list holds no CPU.
pub fn cpu_list_count(list: &str) -> Result<u64, String> {
    let bad = || format!("malformed CPU list {list:?}");
    let mut count = 0_u64;
    for part in list.trim().split(',') {
        let (first, end) = part.split_once('-').unwrap_or((part, part));
        let first: u64 = first.trim().parse().map_err(|_| bad())?;
        let end: u64 = end.trim().parse().map_err(|_| bad())?;
        if end < first {
            return Err(bad());
        }
        count += end - first + 1;
    }
    if count == 0 {
        return Err(bad());
    }
    Ok(count)
}
