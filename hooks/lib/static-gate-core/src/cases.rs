//! The test cases a source file declares (`lint-gate cases`), for the driver's red check: which of them did a change touch.
//!
//! JavaScript and TypeScript: a case is a call whose name (`it`, `test.only`, `it.each` for `it.each(table)(...)`) matches the
//! case pattern, a group is one that matches the group pattern. A case's lines are its whole call, a table before it
//! included; the table of a group belongs to each of its cases. Go: a top-level function whose name matches, and a method,
//! under its receiver's type; `TestMain(m *testing.M)` is no case. The names come from the caller.
//! A part of a title that only a run knows is written `${expression}`.

use crate::syntax_ccn::nodes::{node_text, receiver_name};
use crate::syntax_ccn::{language_for, parse, PARSE_LIMIT};
use regex::Regex;
use serde_json::{json, Value};
use std::{fs, path::Path, time::Instant};
use tree_sitter::Node;

const UNKNOWN: &str = "${…}";

struct Names {
    cases: Regex,
    groups: Option<Regex>,
}

type Lines = Vec<(usize, usize)>;

/// `{"cases": [{"file", "groups", "title", "lines": [[first, last], ...]}, ...]}` of files. A file that cannot be read or
/// parsed fails the whole list, and the message names it and the line. The names are regular expressions.
pub fn of_files(files: &[String], case_names: &str, group_names: Option<&str>) -> Result<Value, String> {
    let pattern = |text: &str| Regex::new(text).map_err(|e| format!("not a regular expression: {e}"));
    let names = Names { cases: pattern(case_names)?, groups: group_names.map(pattern).transpose()? };
    let mut all = Vec::new();
    for file in files {
        let source = fs::read_to_string(file).map_err(|e| format!("{file}: can't read ({e})"))?;
        let language = language_of(file).ok_or_else(|| format!("{file}: no grammar for this kind of file"))?;
        let (grammar, _) = language_for(language, file).ok_or_else(|| format!("{file}: no grammar for {language}"))?;
        let tree = parse(&source, file, &grammar, Instant::now() + PARSE_LIMIT).map_err(|e| e.0)?;
        let mut found = Found { file, source: &source, names: &names, cases: Vec::new() };
        if language == "go" {
            found.go(tree.root_node());
        } else {
            found.script(tree.root_node());
        }
        all.append(&mut found.cases);
    }
    Ok(json!({ "cases": all }))
}

fn language_of(file: &str) -> Option<&'static str> {
    match Path::new(file).extension()?.to_str()? {
        "go" => Some("go"),
        "ts" | "mts" | "cts" | "tsx" => Some("typescript"),
        "js" | "mjs" | "cjs" | "jsx" => Some("javascript"),
        _ => None,
    }
}

fn lines_of(node: Node<'_>) -> (usize, usize) {
    (node.start_position().row + 1, node.end_position().row + 1)
}

fn children(node: Node<'_>) -> Vec<Node<'_>> {
    let mut cursor = node.walk();
    node.named_children(&mut cursor).filter(|child| child.kind() != "comment").collect()
}

struct Found<'a> {
    file: &'a str,
    source: &'a str,
    names: &'a Names,
    cases: Vec<Value>,
}

impl Found<'_> {
    fn text(&self, node: Node<'_>) -> &str {
        node_text(node, self.source)
    }

    fn add(&mut self, groups: &[String], title: &str, lines: &Lines) {
        self.cases.push(json!({ "file": self.file, "groups": groups, "title": title, "lines": lines }));
    }

    fn go(&mut self, root: Node<'_>) {
        for node in children(root) {
            if !matches!(node.kind(), "function_declaration" | "method_declaration") {
                continue;
            }
            let part = |field| node.child_by_field_name(field);
            let name = part("name").map_or("", |name| self.text(name)).to_string();
            let is_main = part("parameters").is_some_and(|list| self.text(list).contains("testing.M)"));
            if self.names.cases.is_match(&name) && !is_main {
                let suite = part("receiver").map(|receiver| receiver_name(receiver, self.source));
                self.add(&Vec::from_iter(suite), &name, &vec![lines_of(node)]);
            }
        }
    }

    fn script(&mut self, root: Node<'_>) {
        let mut stack = vec![(root, Vec::new(), Lines::new())];
        while let Some((node, mut groups, mut tables)) = stack.pop() {
            let mut inner = children(node);
            if let Some((callee, arguments)) = call_of(node).or_else(|| self.typed_template(node)) {
                let name = self.name_of(callee);
                if self.names.groups.as_ref().is_some_and(|groups| groups.is_match(&name)) {
                    groups.push(self.first_title(arguments));
                    if callee.kind() == "call_expression" || node.kind() == "binary_expression" {
                        tables.push((lines_of(node).0, lines_of(arguments).0));
                    }
                    inner = children(arguments);
                } else if self.names.cases.is_match(&name) {
                    let title = self.first_title(arguments);
                    let mut lines = tables.clone();
                    lines.push(lines_of(node));
                    self.add(&groups, &title, &lines);
                    inner = children(arguments);
                }
            }
            for child in inner.into_iter().rev() {
                stack.push((child, groups.clone(), tables.clone()));
            }
        }
    }

    /// The callee and the arguments of ``it.each<Row>`table`(...)``, which the grammar reads as two comparisons.
    fn typed_template<'t>(&self, node: Node<'t>) -> Option<(Node<'t>, Node<'t>)> {
        let sides = |node: Node<'t>, sign: &str| {
            let operator = node.child_by_field_name("operator")?;
            let both = (node.child_by_field_name("left")?, node.child_by_field_name("right")?);
            (self.text(operator) == sign).then_some(both)
        };
        let (typed, call) = sides(node, ">")?;
        let (template, arguments) = call_of(call)?;
        let (callee, _) = sides(typed, "<")?;
        (template.kind() == "template_string").then_some((callee, arguments))
    }

    /// `it.skip.each` of `it.skip.each(table)`: the names of a callee, without the calls between them; empty for any other one.
    fn name_of(&self, callee: Node<'_>) -> String {
        let (mut node, mut names) = (callee, Vec::new());
        loop {
            let next = match node.kind() {
                "identifier" => {
                    names.push(self.text(node));
                    names.reverse();
                    return names.join(".");
                }
                "member_expression" => {
                    names.extend(node.child_by_field_name("property").map(|property| self.text(property)));
                    node.child_by_field_name("object")
                }
                _ => call_of(node).map(|(callee, _)| callee),
            };
            match next {
                Some(inner) => node = inner,
                None => return String::new(),
            }
        }
    }

    fn first_title(&self, arguments: Node<'_>) -> String {
        match children(arguments).first() {
            Some(first) if arguments.kind() == "arguments" => self.title_of(*first),
            _ => UNKNOWN.into(),
        }
    }

    fn title_of(&self, node: Node<'_>) -> String {
        match node.kind() {
            "string" | "template_string" => children(node).into_iter().map(|part| self.title_part(part)).collect(),
            _ => computed(self.text(node)),
        }
    }

    fn title_part(&self, part: Node<'_>) -> String {
        let text = self.text(part);
        match part.kind() {
            "string_fragment" => text.into(),
            "escape_sequence" if matches!(&text[1..], "'" | "\"" | "`" | "\\" | "$") => text[1..].into(),
            "template_substitution" => computed(&text[2..text.len() - 1]),
            _ => UNKNOWN.into(),
        }
    }
}

fn computed(expression: &str) -> String {
    if expression.contains(['}', '\n']) {
        return UNKNOWN.into();
    }
    format!("${{{expression}}}")
}

/// The callee and the arguments (a template for a tagged one) of a call.
fn call_of(node: Node<'_>) -> Option<(Node<'_>, Node<'_>)> {
    if node.kind() != "call_expression" {
        return None;
    }
    Some((node.child_by_field_name("function")?, node.child_by_field_name("arguments")?))
}
