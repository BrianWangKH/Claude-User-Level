//! Python syntax parsing and static config-inventory facts.
//!
//! This module treats source as data. It never imports or evaluates scanned Python.

use ruff_python_ast::{self as ast, visitor::Visitor, Expr, ExprContext, Mod, PythonVersion, Stmt};
use ruff_python_parser::{parse_unchecked, Mode, ParseOptions};
use ruff_text_size::Ranged;
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SyntaxFailure {
    pub message: String,
    pub offset: usize,
}

#[derive(Clone, Debug)]
pub struct ParsedModule {
    pub module: ast::ModModule,
}

/// Parse as CPython 3.12 syntax. Ruff's parser is pinned with the crate so parser behavior is
/// reproducible and source is never executed.
pub fn parse_module(source: &str) -> Result<ParsedModule, SyntaxFailure> {
    parse_module_for(source, PythonVersion::PY312)
}

/// Parse with an explicit CPython-compatible feature version for compatibility probes.
pub fn parse_module_for(
    source: &str,
    version: PythonVersion,
) -> Result<ParsedModule, SyntaxFailure> {
    let parsed = parse_unchecked(
        source,
        ParseOptions::from(Mode::Module).with_target_version(version),
    );
    if let Some(error) = parsed.errors().first() {
        return Err(SyntaxFailure {
            message: error.to_string(),
            offset: error.location.start().to_usize(),
        });
    }
    if let Some(error) = parsed.unsupported_syntax_errors().first() {
        return Err(SyntaxFailure {
            message: error.to_string(),
            offset: 0,
        });
    }
    match parsed.into_syntax() {
        Mod::Module(module) => Ok(ParsedModule { module }),
        _ => unreachable!("module mode always produces a module"),
    }
}

/// Return `ast.unparse`-compatible text for call nodes, used by finding generation and parity checks.
pub fn unparsed_calls(source: &str) -> Result<Vec<(usize, String)>, SyntaxFailure> {
    struct Calls<'a> {
        nodes: Vec<&'a Expr>,
    }
    impl<'a> Visitor<'a> for Calls<'a> {
        fn visit_expr(&mut self, expr: &'a Expr) {
            if matches!(expr, Expr::Call(_)) {
                self.nodes.push(expr);
            }
            ast::visitor::walk_expr(self, expr);
        }
    }
    let parsed = parse_module(source)?;
    let mut calls = Calls { nodes: Vec::new() };
    calls.visit_body(&parsed.module.body);
    let mut result: Vec<_> = calls
        .nodes
        .into_iter()
        .map(|node| {
            (
                line_at(source, usize::from(range(node).start())),
                unparse(node, source),
            )
        })
        .collect();
    result.sort();
    Ok(result)
}

pub fn module_docstring(source: &str) -> Result<Option<String>, SyntaxFailure> {
    let parsed = parse_module(source)?;
    Ok(match parsed.module.body.first() {
        Some(Stmt::Expr(expr)) => match &*expr.value {
            Expr::StringLiteral(value) => Some(value.value.to_str().to_owned()),
            _ => None,
        },
        _ => None,
    })
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LayoutError(pub String);

/// Read the three literal homepath constants without evaluating the scanned file.
pub fn homepath_dirs(label: &str, source: &str) -> Result<Vec<String>, LayoutError> {
    let parsed = parse_module(source).map_err(|error| {
        LayoutError(format!(
            "{label}: can't be read as python ({})",
            error.message
        ))
    })?;
    let mut values = BTreeMap::<String, Literal>::new();
    for stmt in &parsed.module.body {
        if let Stmt::Assign(assign) = stmt {
            if assign.targets.len() == 1 {
                if let Expr::Name(name) = &assign.targets[0] {
                    let key = name.id.to_string();
                    if ["ROLE_DIRS", "ROOT_DIR", "SHARED_DIR", "CONFIG_DIR"].contains(&key.as_str()) {
                        let value = literal(&assign.value).ok_or_else(|| {
                            LayoutError(format!("{label}: {key} is not a literal (ValueError('malformed node or string'))"))
                        })?;
                        values.insert(key, value);
                    }
                }
            }
        }
    }
    let missing: Vec<_> = ["ROLE_DIRS", "ROOT_DIR", "SHARED_DIR", "CONFIG_DIR"]
        .into_iter()
        .filter(|key| !values.contains_key(*key))
        .collect();
    if !missing.is_empty() {
        return Err(LayoutError(format!(
            "{label}: no module-level literal for {}",
            missing.join(", ")
        )));
    }
    let roles = match values.remove("ROLE_DIRS").unwrap() {
        Literal::List(v) | Literal::Tuple(v) => v
            .into_iter()
            .map(|v| match v {
                Literal::String(s) => Ok(s),
                _ => Err(()),
            })
            .collect::<Result<Vec<_>, _>>(),
        _ => Err(()),
    };
    let root = values.remove("ROOT_DIR").and_then(|v| match v {
        Literal::String(s) => Some(s),
        _ => None,
    });
    let shared = values.remove("SHARED_DIR").and_then(|v| match v {
        Literal::String(s) => Some(s),
        _ => None,
    });
    let config = values.remove("CONFIG_DIR").and_then(|v| match v {
        Literal::String(s) => Some(s),
        _ => None,
    });
    let (Ok(roles), Some(shared), Some(config), Some(root)) = (roles, shared, config, root) else {
        return Err(LayoutError(format!(
            "{label}: ROLE_DIRS, ROOT_DIR, SHARED_DIR, CONFIG_DIR are a tuple of names and three names"
        )));
    };
    let mut dirs: Vec<_> = roles
        .into_iter()
        .map(|role| format!("hooks/{role}"))
        .collect();
    dirs.extend([shared, config, root]);
    Ok(dirs)
}

#[derive(Clone, Debug)]
enum Literal {
    String(String),
    List(Vec<Literal>),
    Tuple(Vec<Literal>),
    Other,
}

fn literal(expr: &Expr) -> Option<Literal> {
    match expr {
        Expr::StringLiteral(node) => Some(Literal::String(node.value.to_str().to_owned())),
        Expr::List(node) => node
            .elts
            .iter()
            .map(literal)
            .collect::<Option<Vec<_>>>()
            .map(Literal::List),
        Expr::Tuple(node) => node
            .elts
            .iter()
            .map(literal)
            .collect::<Option<Vec<_>>>()
            .map(Literal::Tuple),
        Expr::Set(node) => node
            .elts
            .iter()
            .map(literal)
            .collect::<Option<Vec<_>>>()
            .map(|_| Literal::Other),
        Expr::Dict(node) => node
            .items
            .iter()
            .all(|item| {
                item.key.as_ref().is_none_or(|key| literal(key).is_some())
                    && literal(&item.value).is_some()
            })
            .then_some(Literal::Other),
        Expr::NumberLiteral(_)
        | Expr::BooleanLiteral(_)
        | Expr::NoneLiteral(_)
        | Expr::EllipsisLiteral(_) => Some(Literal::Other),
        Expr::UnaryOp(node) if matches!(&*node.operand, Expr::NumberLiteral(_)) => {
            Some(Literal::Other)
        }
        _ => None,
    }
}

/// Settings and source-derived facts supplied by the tree adapter. Filesystem checks use
/// `ReferenceLookup` so each original candidate is queried at the point of classification.
#[derive(Clone, Debug, Default)]
pub struct PythonFacts {
    pub config_names: BTreeSet<String>,
    pub keys: BTreeSet<String>,
    pub defaults: BTreeMap<String, Vec<String>>,
    pub generated_lines: BTreeMap<String, BTreeSet<usize>>,
    pub home_modules: BTreeSet<String>,
    pub third_party: BTreeSet<String>,
    pub stdlib_modules: BTreeSet<String>,
    pub home_search: Vec<String>,
}

/// Parse and scan Python source into the same inventory categories as `inventory_python.py`.
pub fn scan_python(
    inventory: &mut crate::Inventory,
    rel: &str,
    source: &str,
    in_tests: bool,
    facts: &PythonFacts,
    lookup: &dyn crate::ReferenceLookup,
) {
    let parsed = match parse_module(source) {
        Ok(parsed) => parsed,
        Err(_) => {
            inventory.add("parse_error", rel, "python", 1);
            return;
        }
    };
    let module = &parsed.module;
    let module_names = module_string_names(&module.body);
    let imported = imported_modules(&module.body);
    let reaches_settings = imported
        .iter()
        .any(|name| facts.home_modules.contains(name))
        || StringCollector::names(module)
            .iter()
            .any(|name| facts.config_names.contains(name));
    let docstrings = docstring_ranges(&module.body);
    let slice_numbers = slice_number_ranges(module);
    let home_regex = home_regex();
    let json_regex = regex::Regex::new(r"[\w./\\-]+\.json\b").expect("static regex");
    let config_receiver =
        regex::Regex::new(r"(?i)conf|default|setting|spec|limit|sel|lang|template|schema|rule")
            .expect("static regex");
    let mut visitor = ScanVisitor {
        inventory,
        rel,
        source,
        in_tests,
        facts,
        module_names,
        reaches_settings,
        docstrings,
        slice_numbers,
        home_regex,
        json_regex,
        config_receiver,
    };
    visitor.visit_body(&module.body);
    if rel == crate::SELF || !lookup.is_gitignored(rel) {
        scan_imports_and_joins(
            visitor.inventory,
            rel,
            source,
            module,
            facts,
            lookup,
            &imported,
        );
    }
}

type Span = (u32, u32);
fn line_at(source: &str, offset: usize) -> usize {
    source[..offset.min(source.len())]
        .bytes()
        .filter(|byte| *byte == b'\n')
        .count()
        + 1
}
fn python_float_repr(value: f64) -> String {
    let mut output = value.to_string();
    if value.is_finite() && !output.contains(['.', 'e', 'E']) {
        output.push_str(".0");
    }
    output
}
fn span(range: ruff_text_size::TextRange) -> Span {
    (range.start().to_u32(), range.end().to_u32())
}

fn home_regex() -> regex::Regex {
    regex::Regex::new(r#"(?:~|\$HOME|\$\{HOME\})/\.claude(?:/[\w./-]*)?"#).expect("home path regex")
}

struct StringCollector {
    values: Vec<String>,
}
impl<'a> Visitor<'a> for StringCollector {
    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::StringLiteral(s) => self.values.push(s.value.to_str().to_owned()),
            Expr::FString(s) => {
                self.values.extend(fstring_strings(&s.value));
            }
            _ => {}
        }
        ast::visitor::walk_expr(self, expr);
    }
}
impl StringCollector {
    fn names(module: &ast::ModModule) -> Vec<String> {
        let mut collector = Self { values: Vec::new() };
        collector.visit_body(&module.body);
        let regex = regex::Regex::new(r"[\w./\\-]+\.json\b").expect("static regex");
        collector
            .values
            .iter()
            .flat_map(|value| {
                regex.find_iter(value).filter_map(|m| {
                    let name = m.as_str().rsplit(['/', '\\']).next().unwrap_or(m.as_str());
                    (!name.starts_with(['.', '-'])).then(|| name.to_owned())
                })
            })
            .collect()
    }
}

fn module_string_names(body: &[Stmt]) -> BTreeMap<String, String> {
    let mut values = BTreeMap::new();
    let mut seen = BTreeSet::new();
    for stmt in body {
        if let Stmt::Assign(assign) = stmt {
            if assign.targets.len() == 1 {
                if let Expr::Name(name) = &assign.targets[0] {
                    let key = name.id.to_string();
                    if !seen.insert(key.clone()) {
                        values.remove(&key);
                    } else if let Expr::StringLiteral(value) = &*assign.value {
                        values.insert(key, value.value.to_str().to_owned());
                    }
                }
            }
        }
    }
    values
}

fn fstring_strings(value: &ast::FStringValue) -> Vec<String> {
    fn elements(values: &ast::InterpolatedStringElements, output: &mut Vec<String>) {
        for element in values {
            match element {
                ast::InterpolatedStringElement::Literal(value) => {
                    output.push(value.value.to_string());
                }
                ast::InterpolatedStringElement::Interpolation(value) => {
                    if let Some(spec) = &value.format_spec {
                        elements(&spec.elements, output);
                    }
                }
            }
        }
    }
    let mut output = Vec::new();
    for part in value.iter() {
        match part {
            ast::FStringPartRef::Literal(value) => output.push(value.value.to_string()),
            ast::FStringPartRef::FString(value) => elements(&value.elements, &mut output),
        }
    }
    output
}

fn imported_modules(body: &[Stmt]) -> BTreeSet<String> {
    struct Imports(BTreeSet<String>);
    impl<'a> Visitor<'a> for Imports {
        fn visit_stmt(&mut self, stmt: &'a Stmt) {
            match stmt {
                Stmt::Import(i) => {
                    for a in &i.names {
                        self.0
                            .insert(a.name.as_ref().split('.').next().unwrap_or("").to_owned());
                    }
                }
                Stmt::ImportFrom(i) if i.level == 0 => {
                    if let Some(name) = &i.module {
                        self.0
                            .insert(name.as_str().split('.').next().unwrap_or("").to_owned());
                    }
                }
                _ => {}
            }
            ast::visitor::walk_stmt(self, stmt);
        }
    }
    let mut result = Imports(BTreeSet::new());
    result.visit_body(body);
    result.0
}

fn docstring_ranges(body: &[Stmt]) -> BTreeSet<Span> {
    fn collect(body: &[Stmt], out: &mut BTreeSet<Span>) {
        if let Some(Stmt::Expr(expr)) = body.first() {
            if let Expr::StringLiteral(s) = &*expr.value {
                out.insert(span(s.range));
            }
        }
        for stmt in body {
            match stmt {
                Stmt::FunctionDef(n) => collect(&n.body, out),
                Stmt::ClassDef(n) => collect(&n.body, out),
                _ => {}
            }
        }
    }
    let mut out = BTreeSet::new();
    collect(body, &mut out);
    out
}

fn slice_number_ranges(module: &ast::ModModule) -> BTreeSet<Span> {
    struct Slices(BTreeSet<Span>);
    impl<'a> Visitor<'a> for Slices {
        fn visit_expr(&mut self, expr: &'a Expr) {
            if let Expr::Slice(slice) = expr {
                for part in [&slice.lower, &slice.upper, &slice.step]
                    .into_iter()
                    .flatten()
                {
                    match &**part {
                        Expr::NumberLiteral(number) => {
                            self.0.insert(span(number.range));
                        }
                        Expr::UnaryOp(unary) if matches!(unary.op, ast::UnaryOp::USub) => {
                            if let Expr::NumberLiteral(number) = &*unary.operand {
                                self.0.insert(span(number.range));
                            }
                        }
                        _ => {}
                    }
                }
            }
            ast::visitor::walk_expr(self, expr);
        }
    }
    let mut result = Slices(BTreeSet::new());
    result.visit_body(&module.body);
    result.0
}

struct ScanVisitor<'a> {
    inventory: &'a mut crate::Inventory,
    rel: &'a str,
    source: &'a str,
    in_tests: bool,
    facts: &'a PythonFacts,
    module_names: BTreeMap<String, String>,
    reaches_settings: bool,
    docstrings: BTreeSet<Span>,
    slice_numbers: BTreeSet<Span>,
    home_regex: regex::Regex,
    json_regex: regex::Regex,
    config_receiver: regex::Regex,
}
impl ScanVisitor<'_> {
    fn string(&mut self, value: &str) {
        for m in self.home_regex.find_iter(value) {
            if value[..m.start()]
                .chars()
                .next_back()
                .is_some_and(|ch| ch.is_alphanumeric() || ch == '_' || ch == '$' || ch == '~')
            {
                continue;
            }
            self.inventory.add(
                "home_path",
                self.rel,
                m.as_str().trim_end_matches(['/', '.']),
                1,
            );
        }
        for m in self.json_regex.find_iter(value) {
            let name = m.as_str().rsplit(['/', '\\']).next().unwrap_or(m.as_str());
            if name.starts_with(['.', '-']) {
                continue;
            }
            self.inventory.add(
                if self.facts.config_names.contains(name) {
                    "config_ref"
                } else {
                    "state_ref"
                },
                self.rel,
                name,
                1,
            );
        }
    }
    fn is_environ(expr: &Expr) -> bool {
        dotted(expr).is_some_and(|s| s == "os.environ" || s == "environ")
    }
    fn const_string(&self, expr: &Expr) -> Option<String> {
        match expr {
            Expr::StringLiteral(s) => Some(s.value.to_str().to_owned()),
            Expr::Name(n) => self.module_names.get(n.id.as_str()).cloned(),
            _ => None,
        }
    }
    fn env(&mut self, kind: &str, name: &str) {
        self.inventory.env(self.rel, kind, name, self.in_tests);
    }
}

impl<'a> Visitor<'a> for ScanVisitor<'a> {
    fn visit_expr(&mut self, expr: &'a Expr) {
        match expr {
            Expr::StringLiteral(s) if !self.docstrings.contains(&span(s.range)) => {
                self.string(s.value.to_str())
            }
            Expr::FString(s) => {
                for value in fstring_strings(&s.value) {
                    self.string(&value);
                }
            }
            Expr::NumberLiteral(n)
                if !self.in_tests && !self.slice_numbers.contains(&span(n.range)) =>
            {
                let value = self
                    .source
                    .get(usize::from(n.range.start())..usize::from(n.range.end()))
                    .unwrap_or("");
                if !value.ends_with('j') && !value.ends_with('J') {
                    let line = line_at(self.source, usize::from(n.range.start()));
                    match &n.value {
                        ast::Number::Int(value) => self.inventory.number(
                            self.rel,
                            &value.to_string(),
                            "literal",
                            line,
                            &self.facts.defaults,
                            &self.facts.generated_lines,
                        ),
                        ast::Number::Float(value) => {
                            let shown = python_float_repr(*value);
                            let integer_key = (value.is_finite() && value.fract() == 0.0)
                                .then(|| format!("{value:.0}"));
                            let keys = self.facts.defaults.get(&shown).or_else(|| {
                                integer_key
                                    .as_ref()
                                    .and_then(|key| self.facts.defaults.get(key))
                            });
                            let generated = self
                                .facts
                                .generated_lines
                                .get(self.rel)
                                .is_some_and(|lines| lines.contains(&line));
                            if !generated {
                                if let Some(keys) = keys.filter(|keys| !keys.is_empty()) {
                                    self.inventory.add(
                                        "literal",
                                        self.rel,
                                        &format!("{shown} = {}", keys.join(", ")),
                                        1,
                                    );
                                }
                            }
                        }
                        ast::Number::Complex { .. } => {}
                    }
                }
            }
            Expr::Subscript(n) if Self::is_environ(&n.value) => {
                if let Some(key) = self.const_string(&n.slice) {
                    self.env(
                        if n.ctx == ExprContext::Store {
                            "env_set"
                        } else {
                            "env_read"
                        },
                        &key,
                    );
                }
            }
            Expr::Compare(n) if n.operands.iter().skip(1).any(Self::is_environ) => {
                if let Some(key) = self.const_string(&n.operands[0]) {
                    self.env("env_read", &key);
                }
            }
            Expr::Dict(n) => {
                let unpacked = n
                    .items
                    .iter()
                    .any(|item| item.key.is_none() && Self::is_environ(&item.value));
                if unpacked {
                    let names: Vec<_> = n
                        .items
                        .iter()
                        .filter_map(|item| match item.key.as_ref() {
                            Some(Expr::StringLiteral(value)) => {
                                Some(value.value.to_str().to_owned())
                            }
                            _ => None,
                        })
                        .collect();
                    for key in names {
                        self.env("env_set", &key);
                    }
                }
            }
            Expr::Call(n) => {
                let name = dotted(&n.func).unwrap_or_default();
                if name == "Path.home" || name == "pathlib.Path.home" {
                    self.inventory.add("home_path", self.rel, "Path.home()", 1);
                }
                if let Some(arg) = n.arguments.args.first() {
                    let key = self.const_string(arg);
                    if name == "os.getenv" {
                        if let Some(key) = &key {
                            self.env("env_read", key);
                        }
                    }
                    if let Expr::Attribute(method) = &*n.func {
                        if name == "homeconfig.env" {
                            if let Some(key) = &key {
                                self.inventory.add("env_lookup", self.rel, key, 1);
                            }
                        }
                        if Self::is_environ(&method.value)
                            && matches!(method.attr.as_str(), "get" | "setdefault" | "pop")
                        {
                            if let Some(key) = &key {
                                self.env(
                                    if method.attr.as_str() == "setdefault" {
                                        "env_set"
                                    } else {
                                        "env_read"
                                    },
                                    key,
                                );
                            }
                        }
                        if matches!(method.attr.as_str(), "setenv" | "delenv") {
                            if let Some(key) = &key {
                                self.env("env_set", key);
                            }
                        }
                        if method.attr.as_str() == "get"
                            && n.arguments.args.len() == 2
                            && !self.in_tests
                            && self.reaches_settings
                            && !Self::is_environ(&method.value)
                        {
                            if let Some(key) = key.filter(|k| self.facts.keys.contains(k)) {
                                let receiver = unparse(&method.value, self.source);
                                if key.contains('_') || self.config_receiver.is_match(&receiver) {
                                    let fallback = unparse(&n.arguments.args[1], self.source);
                                    if !name.ends_with("homeconfig.get") {
                                        self.inventory.add(
                                            "fallback",
                                            self.rel,
                                            &format!("{key} -> {fallback}"),
                                            1,
                                        );
                                    }
                                }
                            }
                        }
                    }
                }
            }
            _ => {}
        }
        ast::visitor::walk_expr(self, expr);
    }
}

fn dotted(expr: &Expr) -> Option<String> {
    match expr {
        Expr::Name(n) => Some(n.id.to_string()),
        Expr::Attribute(n) => Some(format!("{}.{}", dotted(&n.value)?, n.attr)),
        Expr::Call(n) => Some(format!("{}()", dotted(&n.func)?)),
        _ => None,
    }
}
fn unparse(expr: &Expr, source: &str) -> String {
    match expr {
        Expr::Name(n) => n.id.to_string(),
        Expr::StringLiteral(n) => py_repr(n.value.to_str()),
        Expr::NumberLiteral(n) => match &n.value {
            ast::Number::Int(value) => value.to_string(),
            ast::Number::Float(value) => python_float_repr(*value),
            ast::Number::Complex { real, imag } if *real == 0.0 => {
                format!("{}j", python_float_repr(*imag).trim_end_matches(".0"))
            }
            ast::Number::Complex { real, imag } if *imag == 0.0 => python_float_repr(*real),
            ast::Number::Complex { real, imag } => {
                format!("({real}{}{imag}j)", if *imag < 0.0 { "" } else { "+" })
            }
        },
        Expr::BooleanLiteral(n) => if n.value { "True" } else { "False" }.to_owned(),
        Expr::NoneLiteral(_) => "None".to_owned(),
        Expr::EllipsisLiteral(_) => "...".to_owned(),
        Expr::Attribute(n) => format!("{}.{}", unparse(&n.value, source), n.attr),
        Expr::Call(n) => {
            let mut args: Vec<_> = n
                .arguments
                .args
                .iter()
                .map(|arg| unparse(arg, source))
                .collect();
            args.extend(n.arguments.keywords.iter().map(|kw| match &kw.arg {
                Some(name) => format!("{}={}", name, unparse(&kw.value, source)),
                None => format!("**{}", unparse(&kw.value, source)),
            }));
            format!("{}({})", unparse(&n.func, source), args.join(", "))
        }
        Expr::Subscript(n) => format!(
            "{}[{}]",
            unparse(&n.value, source),
            unparse(&n.slice, source)
        ),
        Expr::UnaryOp(n) => format!("{}{}", unary_token(n.op), unparse(&n.operand, source)),
        Expr::BinOp(n) => format!(
            "{} {} {}",
            unparse(&n.left, source),
            binary_token(n.op),
            unparse(&n.right, source)
        ),
        Expr::BoolOp(n) => n
            .values
            .iter()
            .map(|v| unparse(v, source))
            .collect::<Vec<_>>()
            .join(if matches!(n.op, ast::BoolOp::And) {
                " and "
            } else {
                " or "
            }),
        Expr::List(n) => format!(
            "[{}]",
            n.elts
                .iter()
                .map(|v| unparse(v, source))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Expr::Tuple(n) => {
            let values = n
                .elts
                .iter()
                .map(|v| unparse(v, source))
                .collect::<Vec<_>>()
                .join(", ");
            if n.elts.len() == 1 {
                format!("{values},")
            } else {
                values
            }
        }
        Expr::Dict(n) => format!(
            "{{{}}}",
            n.items
                .iter()
                .map(|i| match &i.key {
                    Some(k) => format!("{}: {}", unparse(k, source), unparse(&i.value, source)),
                    None => format!("**{}", unparse(&i.value, source)),
                })
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Expr::Slice(n) => format!(
            "{}:{}{}",
            n.lower
                .as_deref()
                .map(|v| unparse(v, source))
                .unwrap_or_default(),
            n.upper
                .as_deref()
                .map(|v| unparse(v, source))
                .unwrap_or_default(),
            n.step
                .as_deref()
                .map(|v| format!(":{}", unparse(v, source)))
                .unwrap_or_default()
        ),
        _ => source
            .get(usize::from(expr.range().start())..usize::from(expr.range().end()))
            .unwrap_or("")
            .trim()
            .to_owned(),
    }
}

fn py_repr(value: &str) -> String {
    let single_quotes = value.chars().filter(|ch| *ch == '\'').count();
    let double_quotes = value.chars().filter(|ch| *ch == '"').count();
    let quote = if single_quotes == 0 || (single_quotes > 0 && double_quotes >= single_quotes) {
        '\''
    } else {
        '"'
    };
    let mut out = String::from(quote);
    for ch in value.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if c.is_control() && (c as u32) <= 0xff => {
                out.push_str(&format!("\\x{:02x}", c as u32))
            }
            c if c.is_control() && (c as u32) <= 0xffff => {
                out.push_str(&format!("\\u{:04x}", c as u32))
            }
            c if c.is_control() => out.push_str(&format!("\\U{:08x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn unary_token(op: ast::UnaryOp) -> &'static str {
    match op {
        ast::UnaryOp::UAdd => "+",
        ast::UnaryOp::USub => "-",
        ast::UnaryOp::Invert => "~",
        ast::UnaryOp::Not => "not ",
    }
}
fn binary_token(op: ast::Operator) -> &'static str {
    match op {
        ast::Operator::Add => "+",
        ast::Operator::Sub => "-",
        ast::Operator::Mult => "*",
        ast::Operator::MatMult => "@",
        ast::Operator::Div => "/",
        ast::Operator::FloorDiv => "//",
        ast::Operator::Mod => "%",
        ast::Operator::Pow => "**",
        ast::Operator::LShift => "<<",
        ast::Operator::RShift => ">>",
        ast::Operator::BitOr => "|",
        ast::Operator::BitXor => "^",
        ast::Operator::BitAnd => "&",
    }
}

fn scan_imports_and_joins(
    inventory: &mut crate::Inventory,
    rel: &str,
    source: &str,
    module: &ast::ModModule,
    facts: &PythonFacts,
    lookup: &dyn crate::ReferenceLookup,
    _imports: &BTreeSet<String>,
) {
    struct Nodes<'a> {
        joins: Vec<&'a Expr>,
        imports: Vec<&'a Stmt>,
    }
    impl<'a> Visitor<'a> for Nodes<'a> {
        fn visit_expr(&mut self, expr: &'a Expr) {
            if is_join(expr) {
                self.joins.push(expr);
            }
            ast::visitor::walk_expr(self, expr);
        }
        fn visit_stmt(&mut self, stmt: &'a Stmt) {
            if matches!(stmt, Stmt::Import(_) | Stmt::ImportFrom(_)) {
                self.imports.push(stmt);
            }
            ast::visitor::walk_stmt(self, stmt);
        }
    }
    let mut nodes = Nodes {
        joins: Vec::new(),
        imports: Vec::new(),
    };
    nodes.visit_body(&module.body);
    let assigned = single_string_assignments(&module.body);
    let inner_joins: BTreeSet<*const Expr> = nodes
        .joins
        .iter()
        .copied()
        .filter_map(|expr| join_base(expr))
        .map(std::ptr::from_ref)
        .collect();
    for expr in &nodes.joins {
        if inner_joins.contains(&std::ptr::from_ref(*expr)) {
            continue;
        }
        match path_value(expr, rel, &assigned, &mut BTreeSet::new()) {
            PathValue::Dynamic => inventory.unchecked(rel, "dynamic join"),
            PathValue::Location(path) => {
                let line = source[..usize::from(range(expr).start()).min(source.len())]
                    .bytes()
                    .filter(|b| *b == b'\n')
                    .count()
                    + 1;
                let shown = unparse(expr, source);
                crate::check_ref(inventory, lookup, rel, line, &[path], &shown, "python join");
            }
            _ => {}
        }
    }
    let mut dirs = vec![rel
        .rsplit_once('/')
        .map_or(".", |(dir, _)| if dir.is_empty() { "." } else { dir })
        .to_owned()];
    let mut dynamic_path = false;
    for stmt in &nodes.imports {
        if let Stmt::ImportFrom(n) = stmt {
            if n.level > 0 {
                inventory.unchecked(rel, "relative import");
            }
        }
    }
    struct SysPath<'a> {
        nodes: Vec<(usize, usize, &'a Expr)>,
        depth: usize,
    }
    impl<'a> Visitor<'a> for SysPath<'a> {
        fn visit_stmt(&mut self, stmt: &'a Stmt) {
            match stmt {
                Stmt::Assign(assign) if is_sys_path(&assign.targets) => match &*assign.value {
                    Expr::List(list) => self.nodes.extend(
                        list.elts
                            .iter()
                            .map(|expr| (self.depth, usize::from(range(expr).start()), expr)),
                    ),
                    Expr::Tuple(tuple) => self.nodes.extend(
                        tuple
                            .elts
                            .iter()
                            .map(|expr| (self.depth, usize::from(range(expr).start()), expr)),
                    ),
                    _ => {}
                },
                Stmt::Expr(e) => {
                    if let Expr::Call(call) = &*e.value {
                        if matches!(
                            dotted(&call.func).as_deref(),
                            Some("sys.path.append" | "sys.path.insert")
                        ) {
                            if let Some(arg) = call.arguments.args.last() {
                                self.nodes
                                    .push((self.depth, usize::from(range(arg).start()), arg));
                            }
                        }
                    }
                }
                _ => {}
            }
            ast::visitor::walk_stmt(self, stmt);
        }

        fn visit_body(&mut self, body: &'a [Stmt]) {
            self.depth += 1;
            ast::visitor::walk_body(self, body);
            self.depth -= 1;
        }
    }
    let mut syspath = SysPath {
        nodes: Vec::new(),
        depth: 0,
    };
    ast::visitor::walk_body(&mut syspath, &module.body);
    syspath
        .nodes
        .sort_by_key(|(depth, offset, _)| (*depth, *offset));
    for (_, _, expr) in syspath.nodes {
        match path_value(expr, rel, &assigned, &mut BTreeSet::new()) {
            PathValue::Location(path) => dirs.push(path),
            _ => dynamic_path = true,
        }
    }
    deduplicate(&mut dirs);
    if _imports.contains("homepath")
        && dirs
            .iter()
            .any(|dir| lookup.is_file(&format!("{dir}/homepath.py")))
    {
        dirs.extend(facts.home_search.iter().cloned());
        deduplicate(&mut dirs);
    }
    for stmt in nodes.imports {
        let names: Vec<String> = match stmt {
            Stmt::Import(n) => n
                .names
                .iter()
                .map(|a| a.name.as_ref().split('.').next().unwrap_or("").to_owned())
                .collect(),
            Stmt::ImportFrom(n) if n.level == 0 => n
                .module
                .iter()
                .map(|m| m.as_str().split('.').next().unwrap_or("").to_owned())
                .collect(),
            _ => Vec::new(),
        };
        for name in names {
            if is_cpython312_stdlib(&name)
                || facts.stdlib_modules.contains(&name)
                || facts.third_party.contains(&name)
                || name == "__future__"
            {
                continue;
            }
            let exists = dirs.iter().any(|dir| {
                let module_dir = format!("{dir}/{name}");
                lookup.is_file(&format!("{dir}/{name}.py")) || lookup.is_dir(&module_dir)
            });
            if exists {
                inventory.add("ref_checked", rel, "python import", 1);
            } else if dynamic_path {
                inventory.unchecked(rel, "import with dynamic sys.path");
            } else {
                let line = source[..usize::from(range_stmt(stmt).start()).min(source.len())]
                    .bytes()
                    .filter(|b| *b == b'\n')
                    .count()
                    + 1;
                inventory.add(
                    "missing_ref",
                    rel,
                    &format!("line {line}: import {name} (not in {})", dirs.join(", ")),
                    1,
                );
            }
        }
    }
}

fn is_cpython312_stdlib(name: &str) -> bool {
    cpython312_stdlib_names().contains(name)
}

pub fn cpython312_stdlib_names() -> &'static BTreeSet<String> {
    static NAMES: std::sync::OnceLock<BTreeSet<String>> = std::sync::OnceLock::new();
    NAMES.get_or_init(|| {
    const NAMES: &str = "__future__ _abc _aix_support _ast _asyncio _bisect _blake2 _bz2 _codecs _codecs_cn _codecs_hk _codecs_iso2022 _codecs_jp _codecs_kr _codecs_tw _collections _collections_abc _compat_pickle _compression _contextvars _crypt _csv _ctypes _curses _curses_panel _datetime _dbm _decimal _elementtree _frozen_importlib _frozen_importlib_external _functools _gdbm _hashlib _heapq _imp _io _json _locale _lsprof _lzma _markupbase _md5 _msi _multibytecodec _multiprocessing _opcode _operator _osx_support _overlapped _pickle _posixshmem _posixsubprocess _py_abc _pydatetime _pydecimal _pyio _pylong _queue _random _scproxy _sha1 _sha2 _sha3 _signal _sitebuiltins _socket _sqlite3 _sre _ssl _stat _statistics _string _strptime _struct _symtable _thread _threading_local _tkinter _tokenize _tracemalloc _typing _uuid _warnings _weakref _weakrefset _winapi _zoneinfo abc aifc antigravity argparse array ast asyncio atexit audioop base64 bdb binascii bisect builtins bz2 cProfile calendar cgi cgitb chunk cmath cmd code codecs codeop collections colorsys compileall concurrent configparser contextlib contextvars copy copyreg crypt csv ctypes curses dataclasses datetime dbm decimal difflib dis doctest email encodings ensurepip enum errno faulthandler fcntl filecmp fileinput fnmatch fractions ftplib functools gc genericpath getopt getpass gettext glob graphlib grp gzip hashlib heapq hmac html http idlelib imaplib imghdr importlib inspect io ipaddress itertools json keyword lib2to3 linecache locale logging lzma mailbox mailcap marshal math mimetypes mmap modulefinder msilib msvcrt multiprocessing netrc nis nntplib nt ntpath nturl2path numbers opcode operator optparse os ossaudiodev pathlib pdb pickle pickletools pipes pkgutil platform plistlib poplib posix posixpath pprint profile pstats pty pwd py_compile pyclbr pydoc pydoc_data pyexpat queue quopri random re readline reprlib resource rlcompleter runpy sched secrets select selectors shelve shlex shutil signal site smtplib sndhdr socket socketserver spwd sqlite3 sre_compile sre_constants sre_parse ssl stat statistics string stringprep struct subprocess sunau symtable sys sysconfig syslog tabnanny tarfile telnetlib tempfile termios textwrap this threading time timeit tkinter token tokenize tomllib trace traceback tracemalloc tty turtle turtledemo types typing unicodedata unittest urllib uu uuid venv warnings wave weakref webbrowser winreg winsound wsgiref xdrlib xml xmlrpc zipapp zipfile zipimport zlib zoneinfo";
    NAMES.split_ascii_whitespace().map(str::to_owned).collect()
    })
}

fn range(expr: &Expr) -> ruff_text_size::TextRange {
    expr.range()
}
fn range_stmt(stmt: &Stmt) -> ruff_text_size::TextRange {
    stmt.range()
}

fn is_sys_path(targets: &[Expr]) -> bool {
    targets.iter().any(|e| match e {
        Expr::Subscript(s) => dotted(&s.value).as_deref() == Some("sys.path"),
        _ => dotted(e).as_deref() == Some("sys.path"),
    })
}

fn deduplicate(items: &mut Vec<String>) {
    let mut seen = BTreeSet::new();
    items.retain(|item| seen.insert(item.clone()));
}
fn is_join(expr: &Expr) -> bool {
    match expr {
        Expr::BinOp(n) => matches!(n.op, ast::Operator::Div),
        Expr::Call(n) => {
            matches!(
                dotted(&n.func).as_deref(),
                Some("os.path.join" | "Path" | "pathlib.Path" | "PurePath" | "pathlib.PurePath")
            ) && (n.arguments.args.len() > 1 || dotted(&n.func).as_deref() == Some("os.path.join"))
                || matches!(&*n.func, Expr::Attribute(a) if a.attr.as_str() == "joinpath")
        }
        _ => false,
    }
}

fn join_base(expr: &Expr) -> Option<&Expr> {
    match expr {
        Expr::BinOp(node) if matches!(node.op, ast::Operator::Div) => Some(&node.left),
        Expr::Call(node)
            if matches!(
                dotted(&node.func).as_deref(),
                Some("os.path.join" | "Path" | "pathlib.Path" | "PurePath" | "pathlib.PurePath")
            ) =>
        {
            node.arguments.args.first()
        }
        Expr::Call(node) => match &*node.func {
            Expr::Attribute(attribute) if attribute.attr.as_str() == "joinpath" => {
                Some(&attribute.value)
            }
            _ => None,
        },
        _ => None,
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum PathValue {
    Location(String),
    Home,
    Dynamic,
    Other,
}
fn single_string_assignments(body: &[Stmt]) -> BTreeMap<String, Expr> {
    struct Assignments {
        values: BTreeMap<String, Expr>,
        seen: BTreeSet<String>,
    }
    impl<'a> Visitor<'a> for Assignments {
        fn visit_stmt(&mut self, stmt: &'a Stmt) {
            match stmt {
                Stmt::Assign(n) if n.targets.len() == 1 => {
                    if let Expr::Name(name) = &n.targets[0] {
                        let key = name.id.to_string();
                        if !self.seen.insert(key.clone()) {
                            self.values.remove(&key);
                        } else {
                            self.values.insert(key, (*n.value).clone());
                        }
                    }
                }
                Stmt::AnnAssign(n) => {
                    if let (Expr::Name(name), Some(value)) = (&*n.target, &n.value) {
                        let key = name.id.to_string();
                        if !self.seen.insert(key.clone()) {
                            self.values.remove(&key);
                        } else {
                            self.values.insert(key, (**value).clone());
                        }
                    }
                }
                _ => {}
            }
            ast::visitor::walk_stmt(self, stmt);
        }
    }
    let mut values = Assignments {
        values: BTreeMap::new(),
        seen: BTreeSet::new(),
    };
    values.visit_body(body);
    values.values
}
fn path_value(
    expr: &Expr,
    rel: &str,
    assigned: &BTreeMap<String, Expr>,
    busy: &mut BTreeSet<String>,
) -> PathValue {
    match expr {
        Expr::Name(n) if n.id.as_str() == "__file__" => PathValue::Location(rel.to_owned()),
        Expr::Name(n) => {
            let Some(value) = assigned.get(n.id.as_str()) else {
                return PathValue::Other;
            };
            if !busy.insert(n.id.to_string()) {
                return PathValue::Other;
            }
            let result = path_value(value, rel, assigned, busy);
            busy.remove(n.id.as_str());
            result
        }
        Expr::StringLiteral(s) => home_literal(s.value.to_str()),
        Expr::Attribute(n) if n.attr.as_str() == "parent" => {
            match path_value(&n.value, rel, assigned, busy) {
                PathValue::Location(p) => PathValue::Location(parent(&p)),
                _ => PathValue::Other,
            }
        }
        Expr::BinOp(n) if matches!(n.op, ast::Operator::Div) => join_path(
            path_value(&n.left, rel, assigned, busy),
            &[(*n.right).clone()],
            assigned,
            busy,
        ),
        Expr::BoolOp(n) if matches!(n.op, ast::BoolOp::Or) => {
            let values: Vec<_> = n
                .values
                .iter()
                .map(|e| path_value(e, rel, assigned, busy))
                .collect();
            values
                .iter()
                .find(|v| matches!(v, PathValue::Location(_)))
                .cloned()
                .or_else(|| values.into_iter().find(|v| *v != PathValue::Other))
                .unwrap_or(PathValue::Other)
        }
        Expr::Call(n) => {
            let name = dotted(&n.func).unwrap_or_default();
            if name == "Path.home" || name == "pathlib.Path.home" {
                return PathValue::Home;
            }
            if matches!(
                name.as_str(),
                "os.path.abspath"
                    | "os.path.realpath"
                    | "os.path.normpath"
                    | "os.path.expanduser"
                    | "str"
                    | "os.fspath"
                    | "Path"
                    | "pathlib.Path"
                    | "PurePath"
                    | "pathlib.PurePath"
            ) && n.arguments.args.len() == 1
            {
                return path_value(&n.arguments.args[0], rel, assigned, busy);
            }
            if name == "os.path.dirname" && n.arguments.args.len() == 1 {
                return match path_value(&n.arguments.args[0], rel, assigned, busy) {
                    PathValue::Location(p) => PathValue::Location(parent(&p)),
                    _ => PathValue::Other,
                };
            }
            if name == "os.path.join"
                || (matches!(
                    name.as_str(),
                    "Path" | "pathlib.Path" | "PurePath" | "pathlib.PurePath"
                ) && n.arguments.args.len() > 1)
            {
                return join_path(
                    path_value(&n.arguments.args[0], rel, assigned, busy),
                    &n.arguments.args[1..],
                    assigned,
                    busy,
                );
            }
            if let Expr::Attribute(a) = &*n.func {
                if a.attr.as_str() == "joinpath" {
                    return join_path(
                        path_value(&a.value, rel, assigned, busy),
                        &n.arguments.args,
                        assigned,
                        busy,
                    );
                }
                if matches!(a.attr.as_str(), "resolve" | "absolute" | "expanduser")
                    && n.arguments.args.is_empty()
                {
                    return path_value(&a.value, rel, assigned, busy);
                }
            }
            PathValue::Other
        }
        _ => PathValue::Other,
    }
}
fn home_literal(s: &str) -> PathValue {
    if s == "~" {
        return PathValue::Home;
    }
    for prefix in ["~/.claude", "$HOME/.claude", "${HOME}/.claude"] {
        if s == prefix
            || s.strip_prefix(prefix)
                .is_some_and(|tail| tail.starts_with('/'))
        {
            let rest = s.strip_prefix(prefix).unwrap_or("").trim_start_matches('/');
            let (kept, stopped) = placeholder_prefix(rest);
            if stopped && kept.is_empty() {
                return PathValue::Other;
            }
            return PathValue::Location(kept.if_empty_dot());
        }
    }
    PathValue::Other
}

fn placeholder_prefix(path: &str) -> (String, bool) {
    let segments: Vec<_> = path.split('/').collect();
    if let Some(index) = segments
        .iter()
        .position(|segment| segment.chars().any(|ch| "<>{}*?$[]".contains(ch)))
    {
        (segments[..index].join("/"), true)
    } else {
        (path.to_owned(), false)
    }
}
trait EmptyDot {
    fn if_empty_dot(self) -> Self;
}
impl EmptyDot for String {
    fn if_empty_dot(self) -> Self {
        if self.is_empty() {
            ".".into()
        } else {
            normalize(&self)
        }
    }
}
fn parent(path: &str) -> String {
    normalize(&format!("{path}/.."))
}
fn normalize(path: &str) -> String {
    let mut out = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                if out.last().is_some_and(|last| *last != "..") {
                    out.pop();
                } else {
                    out.push("..");
                }
            }
            value => out.push(value),
        }
    }
    if out.is_empty() {
        ".".into()
    } else {
        out.join("/")
    }
}
fn join_path(
    base: PathValue,
    parts: &[Expr],
    assigned: &BTreeMap<String, Expr>,
    _busy: &mut BTreeSet<String>,
) -> PathValue {
    if !matches!(base, PathValue::Location(_) | PathValue::Home) {
        return base;
    }
    let mut path = match base {
        PathValue::Home => None,
        PathValue::Location(p) => Some(p),
        _ => unreachable!(),
    };
    for part in parts {
        let text = match part {
            Expr::StringLiteral(s) => Some(s.value.to_str().to_owned()),
            Expr::Name(n) => assigned.get(n.id.as_str()).and_then(|e| {
                if let Expr::StringLiteral(s) = e {
                    Some(s.value.to_str().to_owned())
                } else {
                    None
                }
            }),
            _ => None,
        };
        let Some(mut text) = text else {
            return PathValue::Dynamic;
        };
        if let Some(rest) = text.strip_prefix('/') {
            let _ = rest;
            return PathValue::Other;
        }
        if path.is_none() {
            if text != ".claude" && !text.starts_with(".claude/") {
                return PathValue::Other;
            }
            path = Some(".".into());
            text = text
                .strip_prefix(".claude")
                .unwrap_or("")
                .trim_start_matches('/')
                .to_owned();
            if text.is_empty() {
                continue;
            }
        }
        let segments: Vec<_> = text.split('/').collect();
        let cut = segments
            .iter()
            .position(|segment| segment.chars().any(|ch| "<>{}*?$[]".contains(ch)));
        let kept = cut.map_or(segments.as_slice(), |index| &segments[..index]);
        if !kept.is_empty() {
            path = Some(normalize(&format!("{}/{}", path.unwrap(), kept.join("/"))));
        }
        if cut.is_some() {
            break;
        }
    }
    path.map(PathValue::Location).unwrap_or(PathValue::Other)
}
