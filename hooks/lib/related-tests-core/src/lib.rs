//! The related-test rules, one logic for the session tool (`scripts/related-tests`, the test files of a branch's change)
//! and for mutation-scan's pytest-contexts selection (the related test files of a line no test touches).
//!
//! - The naming rule (`names_of`): a changed file is named by its file name, and a Python file also by its module
//!   name, unless that name is a generic stem (`test`, `conftest`: a word any file may hold). A suffix in
//!   `unnamed_suffixes` (Markdown) names nothing.
//! - The text rule (`names_file`): a name counts only as a whole word, never inside a longer word or a kebab name.
//! - The test file's name (`wildcard`, fnmatch on the file name) and, for the session tool, the guard-paths pattern
//!   of a test path (`path_matches`, scripts/path_patterns.py's rule, which the quality gates use too).
//! - mutation-scan's extra rule (`Related` / `related_test_files`): the test files of a directory the profile names,
//!   whose file name is a name the profile's `test_names` gives, or whose text names the source file.
//!
//! Everything here is pure: the trees are lists of repo-relative paths and the texts are passed in.

use regex::Regex;
use std::collections::BTreeSet;

/// The naming settings of config/home.json hooks: which files name no test and which module names are generic.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Naming {
    /// Suffixes of a changed file that names no test (`.md`): a test reading one skill's text would match every such file.
    pub unnamed_suffixes: Vec<String>,
    /// Python module names any test may hold (`test`, `conftest`): only the file name of such a file names it.
    pub generic_stems: Vec<String>,
}

/// The file name of a repo-relative path (the part after its last `/`).
pub fn basename(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

/// Python's os.path.splitext for a file name: (stem, suffix). A leading dot is no extension.
pub fn splitext(name: &str) -> (&str, &str) {
    match name.rfind('.') {
        Some(index) if index > 0 => (&name[..index], &name[index..]),
        _ => (name, ""),
    }
}

/// The names a changed file is named by (module doc): its file name, and for a Python file its module name when that is
/// not generic. Nothing for a file name that is blank or has an unnamed suffix.
pub fn names_of(path: &str, naming: &Naming) -> Vec<String> {
    let name = basename(path);
    if name.trim().is_empty() || naming.unnamed_suffixes.iter().any(|suffix| name.ends_with(suffix.as_str())) {
        return Vec::new();
    }
    let (stem, suffix) = splitext(name);
    if suffix == ".py" && !stem.trim().is_empty() && !naming.generic_stems.iter().any(|generic| generic == stem) {
        return vec![name.to_string(), stem.to_string()];
    }
    vec![name.to_string()]
}

/// The whole-word matcher of a set of names: a name in a text counts only where no word character or hyphen touches it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Matcher {
    names: Vec<String>,
}

impl Matcher {
    /// None without names. An error for a blank name: its alternative would match any text, so every test file would
    /// be related.
    pub fn new(names: &[String]) -> Result<Option<Matcher>, String> {
        if names.iter().any(|name| name.trim().is_empty()) {
            return Err(format!("an empty name among {names:?} can't be looked for"));
        }
        if names.is_empty() {
            return Ok(None);
        }
        Ok(Some(Matcher { names: names.to_vec() }))
    }

    /// Whether any name occurs in text as a whole word (case-sensitive).
    pub fn is_match(&self, text: &str) -> bool {
        self.names.iter().any(|name| whole_word_in(text, name))
    }
}

/// Whether a word character or a hyphen: the characters that make a name part of a longer word or a kebab name.
fn is_word_char(c: char) -> bool {
    c.is_alphanumeric() || c == '_' || c == '-'
}

fn whole_word_in(text: &str, name: &str) -> bool {
    text.char_indices().any(|(at, _)| {
        text[at..].starts_with(name)
            && !text[..at].chars().next_back().is_some_and(is_word_char)
            && !text[at + name.len()..].chars().next().is_some_and(is_word_char)
    })
}

/// Whether a text names a changed file: its names (`names_of`) occur in it as whole words. A file with no names is
/// named by no text.
pub fn names_file(text: &str, file: &str, naming: &Naming) -> bool {
    Matcher::new(&names_of(file, naming)).ok().flatten().is_some_and(|matcher| matcher.is_match(text))
}

/// fnmatch for a file name: `*` any run, `?` one character, everything else literal.
pub fn wildcard(pattern: &str, name: &str) -> bool {
    let pattern: Vec<char> = pattern.chars().collect();
    let name: Vec<char> = name.chars().collect();
    let mut reach = vec![false; name.len() + 1];
    reach[0] = true;
    for &p in &pattern {
        let mut next = vec![false; name.len() + 1];
        for (i, &ok) in reach.iter().enumerate() {
            if !ok {
                continue;
            }
            match p {
                '*' => next.iter_mut().skip(i).for_each(|slot| *slot = true),
                '?' if i < name.len() => next[i + 1] = true,
                literal if i < name.len() && name[i] == literal => next[i + 1] = true,
                _ => {}
            }
        }
        reach = next;
    }
    reach[name.len()]
}

/// Whether a guard-paths entry is a glob (`*` or `?` in it).
pub fn is_glob(pattern: &str) -> bool {
    pattern.contains('*') || pattern.contains('?')
}

/// The regex of a glob entry (scripts/path_patterns.py globRegex): `*` and `?` stay within one path segment, `**/` is
/// any number of directories (none included), `**` anything. Anchored at both ends, or only at the start for a trailing
/// "/" (every path below the directory the glob names).
fn glob_regex(pattern: &str) -> Option<Regex> {
    let chars: Vec<char> = pattern.chars().collect();
    let mut out = String::from("^");
    let mut i = 0;
    while i < chars.len() {
        let rest: String = chars[i..].iter().take(3).collect();
        if rest == "**/" {
            out.push_str("(?:.*/)?");
            i += 3;
        } else if rest.starts_with("**") {
            out.push_str(".*");
            i += 2;
        } else if chars[i] == '*' {
            out.push_str("[^/]*");
            i += 1;
        } else if chars[i] == '?' {
            out.push_str("[^/]");
            i += 1;
        } else {
            out.push_str(&regex::escape(&chars[i].to_string()));
            i += 1;
        }
    }
    if !pattern.ends_with('/') {
        out.push('$');
    }
    Regex::new(&out).ok()
}

/// Whether a repo-relative path matches one guard-paths entry (scripts/path_patterns.py pathMatches): a glob matches the
/// whole path (or, with a trailing "/", every path below what it matches); "dir/" is a directory prefix; a bare entry is
/// the path itself or a directory prefix.
pub fn path_matches(path: &str, pattern: &str) -> bool {
    if is_glob(pattern) {
        return glob_regex(pattern).is_some_and(|regex| regex.is_match(path));
    }
    if pattern.ends_with('/') {
        return path.starts_with(pattern);
    }
    path == pattern || path.starts_with(&format!("{pattern}/"))
}

/// Whether a repo-relative path lies under a directory of mutation-scan's profile ("." is the whole repo).
fn under(path: &str, dir: &str) -> bool {
    let dir = dir.trim_end_matches('/');
    dir.is_empty() || dir == "." || path.starts_with(&format!("{dir}/"))
}

/// mutation-scan's related-test rules of a select (the profile's test_dirs, test_files and test_names). `dirs` empty:
/// no related tests at all. `dirs` may name {component} (the source file's first path part), `names` {stem} / {file}
/// (the source file's name without and with its extension). `files` are the globs a test file's name has.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Related {
    pub dirs: Vec<String>,
    pub files: Vec<String>,
    pub names: Vec<String>,
    pub naming: Naming,
}

/// The related test files of `file`, sorted: every test file under one of `related.dirs` (for `file`'s component) whose
/// file name is one of `related.names`, or which matches one of `related.files` and whose text names `file` (the text
/// rule). `tree` lists the repo-relative files; `text_of` gives a file's text ("" when it can't be read). A file names
/// itself by no text rule.
pub fn related_test_files(file: &str, related: &Related, tree: &[String], text_of: &dyn Fn(&str) -> String) -> Vec<String> {
    if related.dirs.is_empty() {
        return Vec::new();
    }
    let component = file.split('/').next().unwrap_or(file);
    let dirs: Vec<String> = related.dirs.iter().map(|dir| dir.replace("{component}", component)).collect();
    let base = basename(file);
    let stem = splitext(base).0;
    let names: Vec<String> = related.names.iter().map(|name| name.replace("{stem}", stem).replace("{file}", base)).collect();
    let mut found = BTreeSet::new();
    for path in tree {
        if !dirs.iter().any(|dir| under(path, dir)) {
            continue;
        }
        let name = basename(path);
        let by_name = names.iter().any(|wanted| wanted == name);
        let by_text = path != file
            && related.files.iter().any(|pattern| wildcard(pattern, name))
            && names_file(&text_of(path), file, &related.naming);
        if by_name || by_text {
            found.insert(path.clone());
        }
    }
    found.into_iter().collect()
}
