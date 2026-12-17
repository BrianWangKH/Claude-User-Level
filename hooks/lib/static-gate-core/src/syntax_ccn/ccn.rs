//! Decision counting and owned-line extents for one function body.

use super::*;

pub(super) fn decision(node: Node<'_>, source: &str, lang: &str, in_comp: bool) -> usize {
    let kind = node.kind();
    match lang {
        "rust" => rust::decision(node, source),
        "python" => match kind {
            "if_statement"
            | "elif_clause"
            | "for_statement"
            | "while_statement"
            | "except_clause"
            | "case_clause"
            | "conditional_expression" => 1,
            "boolean_operator" => 1,
            "for_in_clause" => 1,
            "if_clause" if in_comp => 1,
            _ => 0,
        },
        "go" => match kind {
            "if_statement" | "for_statement" => 1,
            "expression_case" | "type_case" | "communication_case" => {
                usize::from(!node_text(node, source).trim_start().starts_with("default"))
            }
            "binary_expression" if matches!(field_text(node, "operator", source), "&&" | "||") => 1,
            _ => 0,
        },
        _ => match kind {
            // for...of, for...in and for await are for_in_statement in the TypeScript and JavaScript grammars.
            "if_statement" | "for_statement" | "for_in_statement" | "while_statement"
            | "do_statement" | "catch_clause" => 1,
            "switch_case" => {
                usize::from(!node_text(node, source).trim_start().starts_with("default"))
            }
            "ternary_expression" => 1,
            "binary_expression"
                if matches!(field_text(node, "operator", source), "&&" | "||" | "??") =>
            {
                1
            }
            "augmented_assignment_expression"
                if matches!(field_text(node, "operator", source), "&&=" | "||=" | "??=") =>
            {
                1
            }
            _ => 0,
        },
    }
}

pub(super) fn is_measured_nested(node: Node<'_>, source: &str, lang: &str) -> bool {
    is_function(node, lang) && function_name(node, source, lang).is_some()
}

pub(super) fn function_ccn(
    root: Node<'_>,
    source: &str,
    lang: &str,
    deadline: Instant,
) -> Result<usize, ComplexityError> {
    let mut total = 1usize;
    let mut stack = vec![(root, false)];
    let mut visited = 0usize;
    while let Some((node, in_comp)) = stack.pop() {
        visited += 1;
        if visited > 1_000_000 || Instant::now() >= deadline {
            return Err(err("syntax analysis resource limit exceeded"));
        }
        if node.id() != root.id()
            && (is_measured_nested(node, source, lang)
                || (lang == "python" && is_class(node, lang)))
        {
            continue;
        }
        let comp = in_comp
            || (lang == "python"
                && matches!(
                    node.kind(),
                    "list_comprehension"
                        | "set_comprehension"
                        | "dictionary_comprehension"
                        | "generator_expression"
                ));
        total = total.saturating_add(decision(node, source, lang, in_comp));
        let mut cursor = node.walk();
        let children: Vec<_> = node.children(&mut cursor).collect();
        for child in children.into_iter().rev() {
            stack.push((child, comp));
        }
    }
    Ok(total)
}

pub(super) fn rows(node: Node<'_>) -> (usize, usize) {
    let start = node.start_position().row;
    let end = node.end_position();
    (
        start,
        if end.column == 0 && node.end_byte() > node.start_byte() {
            end.row.saturating_sub(1)
        } else {
            end.row
        },
    )
}

pub(super) fn line_end(source: &str, start: usize) -> usize {
    source[start..]
        .find('\n')
        .map(|n| start + n)
        .unwrap_or(source.len())
}

pub(super) fn owned_lines(
    node: Node<'_>,
    source: &str,
    lang: &str,
    start_line: usize,
    end_line: usize,
    deadline: Instant,
) -> Vec<usize> {
    let mut excluded = Vec::new();
    let mut stack = vec![node];
    while let Some(parent) = stack.pop() {
        if Instant::now() >= deadline {
            break;
        }
        let mut cursor = parent.walk();
        for child in parent.named_children(&mut cursor) {
            if Instant::now() >= deadline {
                break;
            }
            if is_measured_nested(child, source, lang)
                || (lang == "python" && is_class(child, lang))
            {
                let span = if child
                    .parent()
                    .is_some_and(|p| p.kind() == "decorated_definition")
                {
                    child.parent().unwrap()
                } else {
                    child
                };
                let (first, last) = rows(span);
                excluded.push((first, last));
            } else {
                stack.push(child);
            }
        }
    }
    (start_line.saturating_sub(1)..end_line)
        .filter(|line| !excluded.iter().any(|(a, b)| a <= line && line <= b))
        .collect()
}
