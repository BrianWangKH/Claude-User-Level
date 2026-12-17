//! Tree-sitter node helpers: names, parameter counts and the grammar kinds of each language.

use super::*;

pub(super) fn field_text<'a>(node: Node<'_>, field: &str, source: &'a str) -> &'a str {
    node.child_by_field_name(field)
        .and_then(|n| n.utf8_text(source.as_bytes()).ok())
        .unwrap_or("")
}

pub(super) fn node_text<'a>(node: Node<'_>, source: &'a str) -> &'a str {
    node.utf8_text(source.as_bytes()).unwrap_or("")
}

pub(super) fn is_function(node: Node<'_>, lang: &str) -> bool {
    match lang {
        "rust" => rust::is_function(node),
        "python" => node.kind() == "function_definition",
        "go" => matches!(node.kind(), "function_declaration" | "method_declaration"),
        _ => matches!(
            node.kind(),
            "function_declaration"
                | "method_definition"
                | "function_expression"
                | "arrow_function"
                | "generator_function"
                | "generator_function_declaration"
        ),
    }
}

pub(super) fn is_class(node: Node<'_>, lang: &str) -> bool {
    match lang {
        "rust" => rust::is_class(node),
        "python" => node.kind() == "class_definition",
        "go" => false,
        _ => matches!(
            node.kind(),
            "class_declaration"
                | "abstract_class_declaration"
                | "class"
                | "interface_declaration"
                | "enum_declaration"
                | "internal_module"
                | "module"
        ),
    }
}

pub(super) fn canonical_go_type(mut node: Node<'_>, source: &str) -> String {
    loop {
        let inner = match node.kind() {
            "pointer_type" | "parenthesized_type" => {
                let mut cursor = node.walk();
                let nested = node
                    .named_children(&mut cursor)
                    .find(|child| !child.is_extra());
                nested
            }
            "generic_type" => node.child_by_field_name("type"),
            "qualified_type" => node.child_by_field_name("name"),
            "type_identifier" => return node_text(node, source).to_owned(),
            _ => None,
        };
        let Some(inner) = inner else {
            return String::new();
        };
        node = inner;
    }
}

pub(super) fn receiver_name(node: Node<'_>, source: &str) -> String {
    let mut cursor = node.walk();
    let type_node = node
        .named_children(&mut cursor)
        .find_map(|child| child.child_by_field_name("type"));
    type_node
        .map(|ty| canonical_go_type(ty, source))
        .unwrap_or_default()
}

pub(super) fn simple_identifier(name: &str) -> bool {
    !name.is_empty()
        && name
            .chars()
            .all(|c| c.is_alphanumeric() || c == '_' || c == '$')
}

pub(super) fn object_binding_name(node: Node<'_>, source: &str) -> Option<(String, usize)> {
    let (property, object) = if node.kind() == "method_definition" {
        (node.child_by_field_name("name")?, node.parent()?)
    } else {
        let pair = node.parent()?;
        if pair.kind() != "pair" {
            return None;
        }
        (pair.child_by_field_name("key")?, pair.parent()?)
    };
    if object.kind() != "object" {
        return None;
    }
    let declarator = object.parent()?;
    if declarator.kind() != "variable_declarator"
        || declarator.child_by_field_name("value")?.id() != object.id()
    {
        return None;
    }
    let binding = declarator.child_by_field_name("name")?;
    let object_name = node_text(binding, source);
    let property_name = node_text(property, source);
    if !simple_identifier(object_name) || !simple_identifier(property_name) {
        return None;
    }
    Some((
        format!("{object_name}.{property_name}"),
        property.start_position().column + property_name.len(),
    ))
}

pub(super) fn function_name(node: Node<'_>, source: &str, lang: &str) -> Option<(String, usize)> {
    if lang == "rust" {
        return rust::function_name(node, source);
    }
    if lang == "go" && node.kind() == "method_declaration" {
        let n = field_text(node, "name", source);
        if n.is_empty() {
            return None;
        }
        let recv = node
            .child_by_field_name("receiver")
            .map(|r| receiver_name(r, source))
            .unwrap_or_default();
        let column = node.child_by_field_name("name")?.start_position().column;
        return Some((
            if recv.is_empty() {
                n.to_owned()
            } else {
                format!("{recv}.{n}")
            },
            column + n.len(),
        ));
    }
    if lang == "typescript" {
        if let Some((name, end_column)) = object_binding_name(node, source) {
            return Some((name, end_column));
        }
    }
    if let Some(name) = node.child_by_field_name("name") {
        let text = node_text(name, source);
        if !text.is_empty() {
            return Some((text.to_owned(), name.start_position().column + text.len()));
        }
    }
    if matches!(node.kind(), "arrow_function" | "function_expression") {
        if let Some(parent) = node.parent() {
            let candidate = match parent.kind() {
                "variable_declarator" => parent.child_by_field_name("name"),
                // Include methods stored as class fields only when they have a direct name.
                "public_field_definition" | "field_definition" => {
                    parent.child_by_field_name("name")
                }
                _ => None,
            }?;
            let name = node_text(candidate, source);
            // Destructured bindings have no simple identifier field in supported grammars;
            // reject anything that is not a single identifier/property name.
            if !simple_identifier(name) {
                return None;
            }
            return Some((
                name.to_owned(),
                candidate.start_position().column + name.len(),
            ));
        }
    }
    None
}

pub(super) fn parameter_count(node: Node<'_>, source: &str, lang: &str) -> usize {
    let params = node
        .child_by_field_name("parameters")
        .or_else(|| node.child_by_field_name("parameter"));
    let Some(params) = params else {
        return 0;
    };
    if lang == "rust" {
        return rust::parameter_count(params);
    }
    if lang == "typescript" && params.kind() == "identifier" {
        return 1;
    }
    let mut count = 0usize;
    let mut cursor = params.walk();
    for child in params.named_children(&mut cursor) {
        match lang {
            "python" => {
                if matches!(
                    child.kind(),
                    "identifier"
                        | "typed_parameter"
                        | "default_parameter"
                        | "typed_default_parameter"
                        | "list_splat"
                        | "dictionary_splat"
                ) {
                    count += 1;
                }
            }
            "go" => {
                if matches!(
                    child.kind(),
                    "parameter_declaration" | "variadic_parameter_declaration"
                ) {
                    let mut inner = child.walk();
                    let names = child
                        .named_children(&mut inner)
                        .filter(|n| n.kind() == "identifier")
                        .count();
                    count += names.max(1);
                }
            }
            _ => {
                if matches!(
                    child.kind(),
                    "parameter"
                        | "required_parameter"
                        | "optional_parameter"
                        | "rest_parameter"
                        | "identifier"
                ) {
                    count += 1;
                }
            }
        }
    }
    if lang == "python" || lang == "typescript" {
        let first = params.named_child(0).and_then(|p| {
            if p.kind() == "identifier" {
                Some(node_text(p, source))
            } else {
                p.child_by_field_name("name").map(|n| node_text(n, source))
            }
        });
        if first.is_some_and(|name| {
            matches!(
                (lang, name),
                ("python", "self" | "cls") | ("typescript", "this")
            )
        }) {
            return count.saturating_sub(1);
        }
    }
    count
}

pub(super) fn class_name(node: Node<'_>, source: &str, lang: &str) -> String {
    if lang == "rust" {
        return rust::class_name(node, source);
    }
    let name = field_text(node, "name", source);
    if name.is_empty() {
        "<anonymous>".to_owned()
    } else {
        name.to_owned()
    }
}
