//! Tree-sitter backed CCN analysis for Python, Go, TypeScript, TSX, JavaScript and Rust.
//!
//! Parse errors fail the whole analysis: callers must not make gate decisions from a
//! partial syntax tree. Traversal is iterative so deeply nested source cannot recurse
//! through Rust's call stack.

use crate::complexity::{Analysis, ClassInfo, ComplexityError, FunctionInfo};
use std::{
    ops::ControlFlow,
    time::{Duration, Instant},
};
use tree_sitter::{Language, Node, ParseOptions, Parser, Tree};

mod ccn;
pub(crate) mod nodes;
mod rust;

use ccn::*;
use nodes::*;

pub(crate) const PARSE_LIMIT: Duration = Duration::from_secs(2);

#[derive(Clone)]
struct Context {
    prefix: String,
    class: Option<String>,
}

fn err(message: impl Into<String>) -> ComplexityError {
    ComplexityError(message.into())
}

pub(crate) fn language_for(language: &str, path: &str) -> Option<(Language, &'static str)> {
    match language {
        "python" => Some((tree_sitter_python::LANGUAGE.into(), "python")),
        "go" => Some((tree_sitter_go::LANGUAGE.into(), "go")),
        "typescript" => {
            if path.to_ascii_lowercase().ends_with(".tsx") {
                Some((tree_sitter_typescript::LANGUAGE_TSX.into(), "typescript"))
            } else {
                Some((
                    tree_sitter_typescript::LANGUAGE_TYPESCRIPT.into(),
                    "typescript",
                ))
            }
        }
        // The TSX grammar parses JavaScript and JSX too, so javascript files use it (no separate grammar crate).
        "tsx" | "javascript" => Some((tree_sitter_typescript::LANGUAGE_TSX.into(), "typescript")),
        "rust" => Some((tree_sitter_rust::LANGUAGE.into(), "rust")),
        _ => None,
    }
}

/// The syntax tree of a whole file. Any parse error fails it, with the line of the first one. The parser has a fixed internal
/// stack limit; the deadline bounds adversarially expensive parses.
pub(crate) fn parse(
    source: &str,
    path: &str,
    grammar: &Language,
    deadline: Instant,
) -> Result<Tree, ComplexityError> {
    let mut parser = Parser::new();
    parser
        .set_language(grammar)
        .map_err(|e| err(format!("{path}: parser language setup failed: {e}")))?;
    let mut expired = false;
    let mut progress = |_: &tree_sitter::ParseState| {
        if Instant::now() >= deadline {
            expired = true;
            ControlFlow::Break(())
        } else {
            ControlFlow::Continue(())
        }
    };
    let options = ParseOptions::new().progress_callback(&mut progress);
    let mut read =
        |offset: usize, _: tree_sitter::Point| source.as_bytes().get(offset..).unwrap_or_default();
    let tree = parser
        .parse_with_options(&mut read, None, Some(options))
        .ok_or_else(|| {
            err(format!(
                "{path}: syntax parse cancelled or time limit exceeded"
            ))
        })?;
    if expired || tree.root_node().has_error() {
        let line = first_error(tree.root_node());
        return Err(err(format!(
            "{path}:{line}: syntax tree contains errors or missing nodes"
        )));
    }
    Ok(tree)
}

/// The 1-based line of the first error or missing node under root, the innermost one.
fn first_error(root: Node<'_>) -> usize {
    let mut node = root;
    loop {
        let mut cursor = node.walk();
        let inner = node.children(&mut cursor).find(|child| child.has_error());
        match inner {
            Some(child) => node = child,
            None => return node.start_position().row + 1,
        }
    }
}

/// Analyze syntax supported by the shared gate. `language` is the extension-free language
/// key (`python`, `go`, `typescript`, `javascript` or `rust`); `.tsx` paths select the TSX grammar, and `javascript` always does.
pub(crate) fn analyze(
    source: &str,
    path: &str,
    language: &str,
) -> Result<Analysis, ComplexityError> {
    let (grammar, lang) = language_for(language, path)
        .ok_or_else(|| err(format!("unsupported syntax language: {language}")))?;
    let deadline = Instant::now() + PARSE_LIMIT;
    let tree = parse(source, path, &grammar, deadline)?;

    let mut result = Analysis::default();
    let root = tree.root_node();
    let mut stack = vec![(
        root,
        Context {
            prefix: String::new(),
            class: None,
        },
    )];
    let mut class_indexes = std::collections::HashMap::<String, usize>::new();
    let mut visited = 0usize;
    while let Some((node, ctx)) = stack.pop() {
        visited += 1;
        if visited > 2_000_000 || Instant::now() >= deadline {
            return Err(err(format!(
                "{path}: syntax analysis resource limit exceeded"
            )));
        }
        let mut child_ctx = ctx.clone();
        if is_class(node, lang) {
            let cname = class_name(node, source, lang);
            if !cname.is_empty() {
                let qualified = if ctx.prefix.is_empty() {
                    cname.clone()
                } else {
                    format!("{}.{}", ctx.prefix, cname)
                };
                child_ctx.prefix = qualified.clone();
                child_ctx.class = Some(qualified.clone());
                let (first, last) = rows(node);
                class_indexes.entry(qualified.clone()).or_insert_with(|| {
                    result.classes.push(ClassInfo {
                        name: qualified,
                        start_line: first + 1,
                        end_line: last + 1,
                        method_count: 0,
                        wmc: 0,
                    });
                    result.classes.len() - 1
                });
            }
        }
        if is_function(node, lang) {
            if let Some((own_name, name_end_column)) = function_name(node, source, lang) {
                let go_receiver = if lang == "go" && node.kind() == "method_declaration" {
                    node.child_by_field_name("receiver")
                        .map(|r| receiver_name(r, source))
                        .filter(|s| !s.is_empty())
                } else {
                    None
                };
                let qualified = if go_receiver.is_some() || ctx.prefix.is_empty() {
                    own_name.clone()
                } else {
                    format!("{}.{}", ctx.prefix, own_name)
                };
                let body = node.child_by_field_name("body").unwrap_or(node);
                let ccn = function_ccn(body, source, lang, deadline)?;
                let (first, last) = rows(node);
                let start_line = first + 1;
                let end_line = last + 1;
                let start_byte = source[..node.start_byte().min(source.len())]
                    .rfind('\n')
                    .map(|i| i + 1)
                    .unwrap_or(0);
                let header = source[start_byte..line_end(source, start_byte)]
                    .trim_end_matches('\r')
                    .to_owned();
                let own_lines = owned_lines(node, source, lang, start_line, end_line, deadline);
                if Instant::now() >= deadline {
                    return Err(err(format!(
                        "{path}: syntax analysis resource limit exceeded"
                    )));
                }
                result.functions.push(FunctionInfo {
                    name: qualified.clone(),
                    start_line,
                    end_line,
                    header_line: header,
                    name_end_column,
                    own_lines,
                    ccn,
                    owner: go_receiver.clone().or_else(|| ctx.class.clone()),
                    parameter_count: Some(parameter_count(node, source, lang)),
                });
                if let Some(class) = go_receiver.as_ref().or(ctx.class.as_ref()) {
                    if !class_indexes.contains_key(class) {
                        result.classes.push(ClassInfo {
                            name: class.clone(),
                            start_line,
                            end_line,
                            method_count: 0,
                            wmc: 0,
                        });
                        class_indexes.insert(class.clone(), result.classes.len() - 1);
                    }
                    if let Some(&idx) = class_indexes.get(class) {
                        let entry = &mut result.classes[idx];
                        entry.start_line = entry.start_line.min(start_line);
                        entry.end_line = entry.end_line.max(end_line);
                        entry.method_count += 1;
                        entry.wmc = entry.wmc.saturating_add(ccn);
                    }
                }
                child_ctx.prefix = qualified;
                child_ctx.class = None;
            }
        }
        let mut cursor = node.walk();
        let children: Vec<_> = node.named_children(&mut cursor).collect();
        for child in children.into_iter().rev() {
            stack.push((child, child_ctx.clone()));
        }
    }
    Ok(result)
}
