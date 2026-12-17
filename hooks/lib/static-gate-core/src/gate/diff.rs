//! Changed lines from the diff against the base.

use super::*;

pub(crate) fn changed_lines(root: &Path, base: &str) -> Result<(ChangedLineMap, Vec<String>)> {
    let diff = git(
        root,
        &[
            "diff",
            "-U0",
            "--no-color",
            "--no-ext-diff",
            "-M",
            "--diff-filter=AMR",
            base,
            "--",
        ],
    )?;
    let hunk = Regex::new(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@").unwrap();
    let mut out: BTreeMap<String, BTreeSet<usize>> = BTreeMap::new();
    let mut order = Vec::new();
    let mut path: Option<String> = None;
    for line in diff.lines() {
        if let Some(target) = line.strip_prefix("+++ ") {
            path = if target == "/dev/null" {
                None
            } else {
                Some(target.strip_prefix("b/").unwrap_or(target).to_owned())
            };
            if let Some(p) = &path {
                if !out.contains_key(p) {
                    order.push(p.clone());
                }
                out.entry(p.clone()).or_default();
            }
        } else if let (Some(p), Some(c)) = (&path, hunk.captures(line)) {
            let first: usize = c[1].parse().unwrap_or(0);
            let count: usize = c
                .get(2)
                .map(|m| m.as_str().parse().unwrap_or(1))
                .unwrap_or(1);
            out.entry(p.clone())
                .or_default()
                .extend(first..first.saturating_add(count));
        }
    }
    let untracked = git_bytes(root, &["ls-files", "--others", "--exclude-standard", "-z"])?;
    for bytes in untracked.split(|b| *b == 0).filter(|p| !p.is_empty()) {
        let Ok(path) = std::str::from_utf8(bytes) else {
            continue;
        };
        if path == ".hook-only" || path.starts_with(".hook-only/") {
            continue;
        }
        let Ok(data) = fs::read(root.join(path)) else {
            continue;
        };
        let count = String::from_utf8_lossy(&data).lines().count();
        if count > 0 {
            if !out.contains_key(path) {
                order.push(path.to_owned());
            }
            out.insert(path.to_owned(), (1..=count).collect());
        }
    }
    out.retain(|_, lines| !lines.is_empty());
    order.retain(|p| out.contains_key(p));
    Ok((out, order))
}
