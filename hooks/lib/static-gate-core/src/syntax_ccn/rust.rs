//! Rust grammar kinds: which nodes are measured functions, how they are named, which
//! parameters count, and which nodes add to CCN.

use super::*;

/// Functions with a body and closures. A trait method without a body is a
/// `function_signature_item`, so it is not measured. A closure is measured only when it is
/// bound by `let NAME = |...| ...`, as a TypeScript arrow is measured only when named.
pub(super) fn is_function(node: Node<'_>) -> bool {
    matches!(node.kind(), "function_item" | "closure_expression")
}

/// `impl` blocks group their methods under the implementing type, `trait` blocks under the trait.
pub(super) fn is_class(node: Node<'_>) -> bool {
    matches!(node.kind(), "impl_item" | "trait_item")
}

/// The type or trait name without generic arguments, so `impl<T> Stack<T>` groups under `Stack`.
/// An empty name means no class entry, as for the other languages.
pub(super) fn class_name(node: Node<'_>, source: &str) -> String {
    let field = if node.kind() == "impl_item" {
        "type"
    } else {
        "name"
    };
    field_text(node, field, source)
        .split('<')
        .next()
        .unwrap_or_default()
        .trim()
        .to_owned()
}

pub(super) fn function_name(node: Node<'_>, source: &str) -> Option<(String, usize)> {
    let name = match node.kind() {
        "function_item" => node.child_by_field_name("name")?,
        "closure_expression" => let_bound_identifier(node)?,
        _ => return None,
    };
    let text = node_text(name, source);
    if text.is_empty() {
        return None;
    }
    Some((text.to_owned(), name.start_position().column + text.len()))
}

/// The identifier of `let NAME = <closure>;` when the closure is the whole initializer.
fn let_bound_identifier(closure: Node<'_>) -> Option<Node<'_>> {
    let declaration = closure
        .parent()
        .filter(|parent| parent.kind() == "let_declaration")?;
    if declaration.child_by_field_name("value")?.id() != closure.id() {
        return None;
    }
    let pattern = declaration.child_by_field_name("pattern")?;
    (pattern.kind() == "identifier").then_some(pattern)
}

/// Parameters without `self`. A closure's parameter list holds patterns, so every named child
/// counts; comments are extras and do not.
pub(super) fn parameter_count(params: Node<'_>) -> usize {
    let mut cursor = params.walk();
    params
        .named_children(&mut cursor)
        .filter(|child| !child.is_extra() && child.kind() != "self_parameter")
        .count()
}

/// Decision points of Rust, each by the rule the other languages use for its equivalent:
/// - `if` (also `if let`, a `let_condition` inside the same node), `while` (also `while let`),
///   `for`: one each, as Python, Go and TypeScript count their loops and `if`s.
/// - `loop`: one. Go counts its `for {}` infinite loop, the same construct, as a decision.
/// - `?` (`try_expression`): one. It is an early-return path, like Go's `if err != nil`.
/// - `&&` and `||`: one each, binary or inside a let chain, as Go and TypeScript count them.
/// - a match arm: one, except a bare `_` arm, as Go and TypeScript do not count `default`.
///   A guarded `_ if ...` arm is a real conditional path and counts. Python counts `case _`
///   too; that is the one place the languages disagree.
pub(super) fn decision(node: Node<'_>, source: &str) -> usize {
    match node.kind() {
        "if_expression" | "while_expression" | "for_expression" | "loop_expression"
        | "try_expression" => 1,
        "match_arm" => usize::from(!is_wildcard_arm(node, source)),
        "binary_expression" if matches!(field_text(node, "operator", source), "&&" | "||") => 1,
        "let_chain" => {
            let mut cursor = node.walk();
            node.children(&mut cursor)
                .filter(|child| child.kind() == "&&")
                .count()
        }
        _ => 0,
    }
}

fn is_wildcard_arm(arm: Node<'_>, source: &str) -> bool {
    let Some(pattern) = arm.child_by_field_name("pattern") else {
        return false;
    };
    pattern.child_by_field_name("condition").is_none() && node_text(pattern, source).trim() == "_"
}
