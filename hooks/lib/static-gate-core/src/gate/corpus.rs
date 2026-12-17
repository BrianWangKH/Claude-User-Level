//! The corpus the duplicate rule compares against.

use super::*;

pub(crate) fn load_corpus(
    root: &Path,
    changes: &BTreeMap<String, BTreeMap<String, BTreeSet<usize>>>,
    langs: &Value,
    excludes: &[Value],
    changed_texts: &BTreeMap<String, String>,
    deadline: Option<Instant>,
) -> Result<BTreeMap<String, Vec<CorpusFile>>> {
    let listing = git_bytes(root, &["ls-files", "-z"])?;
    let mut paths: BTreeSet<String> = listing
        .split(|b| *b == 0)
        .filter_map(|s| std::str::from_utf8(s).ok())
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    let untracked = git_bytes(root, &["ls-files", "--others", "--exclude-standard", "-z"])?;
    paths.extend(
        untracked
            .split(|b| *b == 0)
            .filter_map(|s| std::str::from_utf8(s).ok())
            .filter(|s| !s.is_empty() && !s.starts_with(".hook-only/"))
            .map(str::to_owned),
    );
    let mut result = BTreeMap::new();
    for lang in changes.keys() {
        let mut files = Vec::new();
        for path in &paths {
            if language_for(path, langs) != Some(lang.as_str()) || is_excluded(path, excludes) {
                continue;
            }
            tick(deadline)?;
            let full = root.join(path);
            if fs::symlink_metadata(&full)
                .map(|m| !m.file_type().is_file())
                .unwrap_or(true)
            {
                continue;
            }
            let text = if let Some(text) = changed_texts.get(path) {
                text.clone()
            } else if let Ok(text) = fs::read_to_string(&full) {
                text
            } else {
                continue;
            };
            files.push(CorpusFile {
                path: path.clone(),
                text,
            });
        }
        for path in changes.get(lang).into_iter().flat_map(|m| m.keys()) {
            if !files.iter().any(|f| &f.path == path) {
                if let Some(text) = changed_texts.get(path) {
                    files.push(CorpusFile {
                        path: path.clone(),
                        text: text.clone(),
                    });
                }
            }
        }
        files.sort_by(|a, b| a.path.cmp(&b.path));
        result.insert(lang.clone(), files);
    }
    Ok(result)
}
