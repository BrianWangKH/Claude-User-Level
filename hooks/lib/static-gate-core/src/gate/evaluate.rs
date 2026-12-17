//! Evaluation of one event: diff base, limits, changed files and languages.

use super::*;

pub(crate) fn evaluate(
    root: &Path,
    quality: &Value,
    _deadline: Option<Instant>,
) -> Result<Option<Evaluation>> {
    let mode = flow_mode(root)?;
    let Some(base) = diff_base(root, &mode)? else {
        return Ok(None);
    };
    let repo = git_show_json(root, &base, CONFIG_FILE)?.unwrap_or_else(|| json!({}));
    let (_repo_langs, off) = repo_languages(repo.get("languages"))?;
    let mut limits = quality.clone();
    if let (Some(dst), Some(src)) = (
        limits.as_object_mut(),
        repo.get("limits").and_then(Value::as_object),
    ) {
        for (k, v) in src {
            if matches!(
                k.as_str(),
                "developer_blocks" | "marker_max_new" | "hook_timeout_seconds"
            ) {
                return Err(Error::Config(format!(
                    "{CONFIG_FILE}: limits.{k} was renamed; use the current quality limit name"
                )));
            }
            dst.insert(k.clone(), v.clone());
        }
    }
    validate_limits(&limits)?;
    let langs: Value = read_json(&home_root()?.join(LANGS_FILE))?;
    let (mut changes, changed_order) = changed_lines(root, &base)?;
    let excludes = repo
        .get("exclude")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    changes.retain(|path, _| {
        let language = language_for(path, &langs);
        language.is_some_and(|lang| !off.contains(lang) && !is_excluded(path, &excludes))
            && root.join(path).is_file()
    });
    if changes.is_empty() {
        return Ok(None);
    }
    let mut by_lang: BTreeMap<String, BTreeMap<String, BTreeSet<usize>>> = BTreeMap::new();
    for (path, lines) in changes {
        if let Some(lang) = language_for(&path, &langs) {
            by_lang
                .entry(lang.to_string())
                .or_default()
                .insert(path, lines);
        }
    }
    if by_lang.is_empty() {
        return Ok(None);
    }
    let mut lang_order = Vec::<String>::new();
    let mut grouped_order: BTreeMap<String, Vec<ChangedFile>> = BTreeMap::new();
    for path in changed_order {
        let Some(language) = language_for(&path, &langs) else {
            continue;
        };
        let Some(lines) = by_lang
            .get(language)
            .and_then(|files| files.get(&path))
            .cloned()
        else {
            continue;
        };
        if !grouped_order.contains_key(language) {
            lang_order.push(language.to_owned());
        }
        grouped_order
            .entry(language.to_owned())
            .or_default()
            .push(ChangedFile {
                language: language.to_owned(),
                path,
                lines,
            });
    }
    let change_order = lang_order
        .iter()
        .flat_map(|lang| grouped_order.remove(lang).unwrap_or_default())
        .collect();
    let home = home_root()?;
    let toolchains = settings(&home, "toolchains").map(|(value, _)| value);
    let unmeasured = unmeasured_languages(&lang_order, &repo, toolchains, &home);
    Ok(Some(Evaluation {
        base,
        langs,
        changes: by_lang,
        texts: BTreeMap::new(),
        base_texts: BTreeMap::new(),
        root: root.to_path_buf(),
        excludes,
        change_order,
        limits,
        unmeasured,
    }))
}
