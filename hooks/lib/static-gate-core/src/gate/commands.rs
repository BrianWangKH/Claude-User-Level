//! Checks of a language profile command: braces, coverage, workers, failure patterns.

use super::*;

pub(crate) fn command_resolution_problem(
    lang: &str,
    merged: &Value,
    repo_keys: &BTreeSet<String>,
    tools: &Value,
    home: &Path,
) -> Option<String> {
    if let Some(problem) = braces_problem(lang, merged, repo_keys) {
        return Some(problem);
    }
    if let Some(problem) = coverage_report_problem(lang, merged) {
        return Some(problem);
    }
    if let Some(problem) = worker_count_problem(lang, merged) {
        return Some(problem);
    }
    if let Some(problem) = failure_pattern_problem(lang, merged) {
        return Some(problem);
    }
    let keys = ["coverage", "test", "suite", "checks", "go_bin", "env"];
    let mut values = Vec::<(String, String)>::new();
    for key in keys {
        if let Some(value) = merged.get(key) {
            collect_strings(value, &format!("languages.{lang}.{key}"), &mut values);
        }
    }
    if let Some(select) = merged.get("select").and_then(Value::as_object) {
        for key in ["pytest", "python", "fallback"] {
            if let Some(value) = select.get(key) {
                collect_strings(
                    value,
                    &format!("languages.{lang}.select.{key}"),
                    &mut values,
                );
            }
        }
    }
    let configured = tools.as_object().cloned().unwrap_or_default();
    for (name, program) in &configured {
        if name.starts_with('_') {
            continue;
        }
        let Some(program) = program.as_str() else {
            return Some(format!(
                "tools.{name} must be a program name or path without braces"
            ));
        };
        if program.is_empty() || program.contains(['{', '}']) {
            return Some(format!(
                "tools.{name} must be a program name or path without braces"
            ));
        }
    }
    for (where_, text) in values {
        for placeholder in placeholders(&text) {
            if runtime_placeholder(&where_, &placeholder) {
                continue;
            }
            let Some(program) = configured.get(&placeholder).and_then(Value::as_str) else {
                return Some(format!(
                    "unknown placeholder {{{placeholder}}} in {where_} (tools in {}: {})",
                    home.join(HOME_CONFIG).display(),
                    configured.keys().cloned().collect::<Vec<_>>().join(", ")
                ));
            };
            if program.is_empty() || program.contains(['{', '}']) {
                return Some(format!(
                    "toolchains.tools.{placeholder} must be a program name or path without braces"
                ));
            }
            if tool_available(program).is_err() {
                let location = if program.starts_with('~') || Path::new(program).is_absolute() {
                    format!("{program:?} is not an executable file")
                } else if program.contains('/') {
                    format!("{program:?} is neither a bare name nor an absolute or ~ path")
                } else {
                    format!("{program:?} is not on PATH")
                };
                return Some(format!("tool {{{placeholder}}} needed by {where_}: {location}; set it in {}/local.json: {{\"toolchains\": {{\"tools\": {{\"{placeholder}\": \"<absolute path>\"}}}}}}", home.join("config").display()));
            }
        }
    }
    None
}

pub(crate) fn braces_problem(lang: &str, merged: &Value, repo_keys: &BTreeSet<String>) -> Option<String> {
    let select = merged.get("select").and_then(Value::as_object);
    let mut values = Vec::new();
    for key in ["coverage", "suite", "test", "checks"] {
        if let Some(value) = merged.get(key) {
            collect_strings(value, &format!("languages.{lang}.{key}"), &mut values);
        }
    }
    if let Some(select) = select {
        for key in ["pytest", "python"] {
            if let Some(value) = select.get(key) {
                collect_strings(
                    value,
                    &format!("languages.{lang}.select.{key}"),
                    &mut values,
                );
            }
        }
        if let Some(fallback) = select.get("fallback") {
            if !fallback.is_string() {
                return Some(format!("languages.{lang}.select.fallback must be a string"));
            }
            if let Some(text) = fallback.as_str() {
                if placeholders(text).iter().any(|name| name != "component")
                    || text.contains('{') != text.contains("{{")
                    || text.contains('}') != text.contains("}}")
                {
                    return Some(format!(
                        "languages.{lang}.select.fallback has invalid braces"
                    ));
                }
            }
        }
    }
    for (where_, text) in values {
        let key = where_
            .strip_prefix(&format!("languages.{lang}."))?
            .split('.')
            .next()?;
        let source = if repo_keys.contains(key) {
            CONFIG_FILE
        } else {
            "the home toolchain profile"
        };
        let mut i = 0;
        while i < text.len() {
            let rest = &text[i..];
            if rest.starts_with("{{") || rest.starts_with("}}") {
                i += 2;
            } else if rest.starts_with('{') {
                let Some(end) = rest.find('}') else {
                    return Some(format!(
                        "languages.{lang}.{key} has an unmatched brace from {source}"
                    ));
                };
                let name = &rest[1..end];
                if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                {
                    return Some(format!(
                        "languages.{lang}.{key} has an invalid placeholder from {source}"
                    ));
                }
                i += end + 1;
            } else if rest.starts_with('}') {
                return Some(format!(
                    "languages.{lang}.{key} has an unmatched brace from {source}"
                ));
            } else {
                i += rest.chars().next().unwrap().len_utf8();
            }
        }
    }
    None
}

pub(crate) fn coverage_report_problem(lang: &str, merged: &Value) -> Option<String> {
    let coverage = merged.get("coverage").and_then(Value::as_array);
    let uses_dir = coverage.is_some_and(|argv| {
        argv.iter()
            .filter_map(Value::as_str)
            .any(|s| placeholders(s).iter().any(|p| p == "report_dir"))
    });
    if let Some(file) = merged.get("coverage_file") {
        let Some(name) = file.as_str().filter(|s| !s.is_empty()) else {
            return Some(format!("languages.{lang}.coverage_file must be a non-empty relative path with no '..' segment"));
        };
        let path = Path::new(name);
        if path.is_absolute() || name.replace('\\', "/").split('/').any(|part| part == "..") {
            return Some(format!("languages.{lang}.coverage_file must be a non-empty relative path with no '..' segment, got {name:?}"));
        }
        if !uses_dir {
            return Some(format!("languages.{lang}.coverage_file is set but languages.{lang}.coverage has no {{report_dir}} to write it in: add {{report_dir}} to the command, or drop coverage_file and write the report to {{report}}"));
        }
    } else if uses_dir {
        return Some(format!("languages.{lang}.coverage uses {{report_dir}} but languages.{lang}.coverage_file is missing: name the report file inside that directory"));
    }
    None
}

pub(crate) fn worker_count_problem(lang: &str, merged: &Value) -> Option<String> {
    for key in ["coverage", "test", "suite"] {
        let Some(argv) = merged.get(key).and_then(Value::as_array) else {
            continue;
        };
        if let Some(reason) = worker_argv_problem(argv, false) {
            return Some(format!("languages.{lang}.{key}: {reason}"));
        }
    }
    if let Some(argv) = merged.pointer("/select/pytest").and_then(Value::as_array) {
        if let Some(reason) = worker_argv_problem(argv, true) {
            return Some(format!("languages.{lang}.select.pytest: {reason}"));
        }
    }
    None
}

pub(crate) fn worker_argv_problem(argv: &[Value], selection: bool) -> Option<String> {
    let args: Vec<&str> = argv.iter().filter_map(Value::as_str).collect();
    let mut count = None;
    let mut fail_fast = None;
    let mut i = 0;
    while i < args.len() {
        let arg = args[i];
        if arg == "--exitfirst"
            || arg.starts_with("--maxfail")
            || arg.contains('x') && arg.starts_with('-') && !arg.starts_with("--")
        {
            fail_fast.get_or_insert(arg);
        }
        if arg == "-n"
            || arg.starts_with("-n=")
            || (arg.starts_with('-') && !arg.starts_with("--") && arg.contains('n'))
        {
            let found = if let Some((_, v)) = arg.split_once('=') {
                Some(v)
            } else if arg == "-n" {
                i += 1;
                args.get(i).copied()
            } else {
                arg.rsplit('n').next().filter(|s| !s.is_empty())
            };
            if found.is_none() {
                return Some("the worker count option has a missing value".into());
            }
            count = found;
        }
        i += 1;
    }
    let count = count?;
    if count == "{workers}" || count == "0" {
        return None;
    }
    if !["auto", "logical"].contains(&count) && !count.bytes().all(|b| b.is_ascii_digit()) {
        return Some(format!(
            "the worker count {count:?} is not {{workers}}, auto, logical or a whole number"
        ));
    }
    if selection {
        return Some(format!("the worker count {count} is fixed, but mutation runs the selection with -x, which xdist can't do (exit 2); use {{workers}}"));
    }
    if let Some(token) = fail_fast {
        return Some(format!("the worker count {count} with the fail-fast option {token}: xdist ends a fail-fast run with exit 2"));
    }
    None
}

pub(crate) fn failure_pattern_problem(lang: &str, merged: &Value) -> Option<String> {
    for key in ["failed_test_pattern", "failed_count_pattern"] {
        let Some(value) = merged.get(key) else {
            continue;
        };
        let Some(pattern) = value.as_str() else {
            return Some(format!("languages.{lang}.{key}: pattern must be a regular expression with exactly one group"));
        };
        let Ok(regex) = Regex::new(pattern) else {
            return Some(format!(
                "languages.{lang}.{key}: {pattern:?} is not a regular expression"
            ));
        };
        if regex.captures_len() != 2 {
            return Some(format!(
                "languages.{lang}.{key}: {pattern:?} must have exactly one group, has {}",
                regex.captures_len() - 1
            ));
        }
    }
    None
}
