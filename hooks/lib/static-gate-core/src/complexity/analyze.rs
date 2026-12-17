//! Generic profile-driven analysis: functions, classes and their metrics.

use super::*;

#[derive(Clone, Debug)]
pub(super) struct Block {
    kind: bool,
    name: String,
    start: usize,
    end: usize,
    head: usize,
    name_end: usize,
}

/// Analyze generic function and class shapes. Invalid profile data returns a named error.
pub fn analyze(source: &str, p: &Value) -> Result<Analysis, ComplexityError> {
    if !p.is_object() {
        return Err(err("language profile must be an object"));
    }
    let body = getstr(p, "body").ok_or_else(|| err("language profile missing body"))?;
    if body != "indent" && body != "brace" {
        return Err(err(format!("unsupported body style {body:?}")));
    }
    if p.get("function").is_none() {
        return Err(err("language profile missing function"));
    }
    // Validate every regular expression field this engine consumes, except the documented
    // Python/TypeScript lookaround forms implemented by predicates above.
    for k in ["class", "decorator", "method_owner"] {
        if let Some(s) = getstr(p, k) {
            rx(s)?;
        }
    }
    let class_re = getstr(p, "class").map(rx).transpose()?;
    let patterns = header_patterns(p)?;
    let counter = Counter::new(p)?;
    let spans = blank_spans(source, p);
    let masked = blanked(source, &spans);
    let counting = counting_text(source, p, &spans)?;
    let lines: Vec<String> = splitlines(&masked).into_iter().map(str::to_owned).collect();
    let count_lines: Vec<String> = splitlines(&counting)
        .into_iter()
        .map(str::to_owned)
        .collect();
    let src_lines: Vec<&str> = splitlines(source);
    let starts = decorator_starts(&lines, p)?;
    let mut blocks = Vec::<Block>::new();
    for i in 0..lines.len() {
        if let Some((name, name_end)) = header_match(&lines[i], &patterns) {
            blocks.push(Block {
                kind: true,
                name,
                start: i,
                end: if body == "indent" {
                    indent_end(&lines, i)
                } else {
                    brace_end(&lines, i, p)
                },
                head: header_start(&lines, i, &starts),
                name_end,
            });
        } else if let Some(name) = class_name(&lines[i], class_re.as_ref()) {
            blocks.push(Block {
                kind: false,
                name,
                start: i,
                end: if body == "indent" {
                    indent_end(&lines, i)
                } else {
                    brace_end(&lines, i, p)
                },
                head: i,
                name_end: 0,
            });
        }
    }
    // Preserve raw names. Compute qualified paths from ancestors without mutating them first.
    let raw = blocks.clone();
    let qual = |idx: usize| -> String {
        let mut ancestors: Vec<&Block> = raw
            .iter()
            .filter(|b| b.start < raw[idx].start && raw[idx].start <= b.end)
            .collect();
        ancestors.sort_by_key(|b| b.start);
        let mut names: Vec<String> = ancestors.iter().map(|b| b.name.clone()).collect();
        names.push(raw[idx].name.clone());
        names.join(".")
    };
    let mut owners = vec![None; raw.len()];
    for i in 0..raw.len() {
        if raw[i].kind {
            let mut ancestors: Vec<usize> = raw
                .iter()
                .enumerate()
                .filter(|(_, b)| b.start < raw[i].start && raw[i].start <= b.end)
                .map(|(j, _)| j)
                .collect();
            ancestors.sort_by_key(|j| raw[*j].start);
            if let Some(&ci) = ancestors.last() {
                if !raw[ci].kind {
                    owners[i] = Some(qual(ci));
                }
            }
        }
    }
    let mut a = Analysis::default();
    for (bi, b) in raw.iter().enumerate().filter(|(_, b)| b.kind) {
        let nested: Vec<&Block> = raw
            .iter()
            .filter(|x| x.start > b.start && x.start <= b.end)
            .collect();
        let own: Vec<usize> = (b.start..=b.end)
            .filter(|line| !nested.iter().any(|x| x.head <= *line && *line <= x.end))
            .collect();
        let text = own
            .iter()
            .map(|i| count_lines[*i].as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let ccn = 1 + counter.count(&text);
        let item = FunctionInfo {
            name: qual(bi),
            start_line: b.start + 1,
            end_line: b.end + 1,
            header_line: src_lines.get(b.start).unwrap_or(&"").to_string(),
            name_end_column: b.name_end,
            parameter_count: None,
            own_lines: own.clone(),
            ccn,
            owner: owners[bi].clone(),
        };
        a.functions.push(item);
    }
    for (bi, b) in raw.iter().enumerate().filter(|(_, b)| !b.kind) {
        let name = qual(bi);
        let methods: Vec<&FunctionInfo> = a
            .functions
            .iter()
            .filter(|f| f.owner.as_deref() == Some(name.as_str()))
            .collect();
        a.classes.push(ClassInfo {
            name,
            start_line: b.start + 1,
            end_line: b.end + 1,
            method_count: methods.len(),
            wmc: methods.iter().map(|f| f.ccn).sum(),
        });
    }
    if let Some(pat) = getstr(p, "method_owner") {
        let re = rx(pat)?;
        let mut owners = Vec::<ClassInfo>::new();
        let mut owner_indices = std::collections::HashMap::<String, usize>::new();
        for f in &mut a.functions {
            // qg_complexity.classEntries matches method_owner with re.match on the masked line (match: at position 0).
            let h = lines.get(f.start_line - 1).map_or("", String::as_str);
            if let Some(c) = re
                .captures(h)
                .filter(|c| c.get(0).is_some_and(|m| m.start() == 0))
            {
                if let Some(m) = c.get(1) {
                    let name = m.as_str().to_string();
                    f.owner = Some(name.clone());
                    let index = *owner_indices.entry(name.clone()).or_insert_with(|| {
                        owners.push(ClassInfo {
                            name: name.clone(),
                            start_line: f.start_line,
                            end_line: f.end_line,
                            method_count: 0,
                            wmc: 0,
                        });
                        owners.len() - 1
                    });
                    let entry = &mut owners[index];
                    entry.start_line = entry.start_line.min(f.start_line);
                    entry.end_line = entry.end_line.max(f.end_line);
                    entry.method_count += 1;
                    entry.wmc += f.ccn;
                }
            }
        }
        a.classes.extend(owners);
    }
    Ok(a)
}

/// Analyze a file with the production parser for supported languages and the generic
/// profile engine for languages whose parsing policy has not migrated.
pub fn analyze_file(
    source: &str,
    path: &str,
    language: &str,
    profile: &Value,
) -> Result<Analysis, ComplexityError> {
    match language {
        "python" | "go" | "typescript" | "javascript" | "rust" => {
            crate::syntax_ccn::analyze(source, path, language)
        }
        _ => analyze(source, profile),
    }
}
