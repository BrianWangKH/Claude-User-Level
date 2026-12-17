//! A reader for the TOML a lockfile is written in (uv.lock): tables, arrays of tables, dotted keys, basic and literal
//! strings (one line or multi-line), arrays, inline tables, integers, floats, booleans, datetimes and comments. Any
//! other syntax, or a key defined twice, is an error: a lockfile this cannot read is never taken as empty. No crate is
//! used, since the gate builds offline from a fixed cache.

use std::collections::BTreeMap;

pub type Table = BTreeMap<String, Value>;

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Str(String),
    /// A number, boolean or datetime: its text is kept only to know it was present.
    Scalar(String),
    Array(Vec<Value>),
    Table(Table),
}

impl Value {
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Value::Str(s) => Some(s),
            _ => None,
        }
    }
}

/// The document's top-level table.
pub fn parse(text: &str) -> Result<Table, String> {
    let mut p = Parser { chars: text.chars().collect(), pos: 0 };
    let mut root = Table::new();
    let mut current: Vec<String> = Vec::new();
    // A table header is defined once per element of the enclosing array of tables: every [[...]] header starts a new
    // element, so the same [package.metadata] may follow each [[package]].
    let mut element = 0usize;
    let mut defined: Vec<(usize, Vec<String>)> = Vec::new();
    loop {
        p.skip_blank_lines()?;
        if p.at_end() {
            return Ok(root);
        }
        if p.peek() == Some('[') {
            p.expect('[')?;
            let array = p.eat_if('[');
            p.skip_spaces();
            let path = p.key_path()?;
            p.skip_spaces();
            p.expect(']')?;
            if array {
                element += 1;
                p.expect(']')?;
                let (parent, last) = path.split_at(path.len() - 1);
                let owner = table_at(&mut root, parent)?;
                let slot = owner.entry(last[0].clone()).or_insert_with(|| Value::Array(Vec::new()));
                match slot {
                    Value::Array(items) => items.push(Value::Table(Table::new())),
                    _ => return Err(format!("{} is already defined as a value, not an array of tables", path.join("."))),
                }
            } else {
                if defined.contains(&(element, path.clone())) {
                    return Err(format!("table {} is defined twice", path.join(".")));
                }
                table_at_or_create(&mut root, &path)?;
                defined.push((element, path.clone()));
            }
            current = path;
        } else {
            let keys = p.key_path()?;
            p.skip_spaces();
            p.expect('=')?;
            p.skip_spaces();
            let value = p.value()?;
            let owner = table_at(&mut root, &current)?;
            insert_dotted(owner, &keys, value)?;
        }
        p.skip_spaces();
        p.end_of_line()?;
    }
}

/// The table at `path`, where an array of tables stands for its last element.
fn table_at<'a>(table: &'a mut Table, path: &[String]) -> Result<&'a mut Table, String> {
    match path.split_first() {
        None => Ok(table),
        Some((segment, rest)) => {
            let next = table
                .get_mut(segment)
                .ok_or_else(|| format!("table {segment} is not defined"))?;
            let inner = match next {
                Value::Table(t) => t,
                Value::Array(items) => match items.last_mut() {
                    Some(Value::Table(t)) => t,
                    _ => return Err(format!("{segment} is not a table")),
                },
                _ => return Err(format!("{segment} is not a table")),
            };
            table_at(inner, rest)
        }
    }
}

/// Like `table_at`, but a missing table is made (for a `[table]` header or a dotted key).
fn table_at_or_create<'a>(table: &'a mut Table, path: &[String]) -> Result<&'a mut Table, String> {
    match path.split_first() {
        None => Ok(table),
        Some((segment, rest)) => {
            let next = table
                .entry(segment.clone())
                .or_insert_with(|| Value::Table(Table::new()));
            let inner = match next {
                Value::Table(t) => t,
                Value::Array(items) => match items.last_mut() {
                    Some(Value::Table(t)) => t,
                    _ => return Err(format!("{segment} is not a table")),
                },
                _ => return Err(format!("{segment} is already a value, not a table")),
            };
            table_at_or_create(inner, rest)
        }
    }
}

fn insert_dotted(table: &mut Table, keys: &[String], value: Value) -> Result<(), String> {
    let (last, parents) = keys.split_last().ok_or("empty key")?;
    let owner = table_at_or_create(table, parents)?;
    if owner.contains_key(last) {
        return Err(format!("key {last} is defined twice"));
    }
    owner.insert(last.clone(), value);
    Ok(())
}

struct Parser {
    chars: Vec<char>,
    pos: usize,
}

impl Parser {
    fn at_end(&self) -> bool {
        self.pos >= self.chars.len()
    }

    fn peek(&self) -> Option<char> {
        self.chars.get(self.pos).copied()
    }

    fn bump(&mut self) -> Option<char> {
        let c = self.peek()?;
        self.pos += 1;
        Some(c)
    }

    fn eat_if(&mut self, want: char) -> bool {
        if self.peek() == Some(want) {
            self.pos += 1;
            true
        } else {
            false
        }
    }

    fn expect(&mut self, want: char) -> Result<(), String> {
        match self.bump() {
            Some(c) if c == want => Ok(()),
            other => Err(format!("expected {want:?} at character {}, found {other:?}", self.pos)),
        }
    }

    fn skip_spaces(&mut self) {
        while matches!(self.peek(), Some(' ' | '\t')) {
            self.pos += 1;
        }
    }

    /// Skips spaces, newlines and comments between statements.
    fn skip_blank_lines(&mut self) -> Result<(), String> {
        loop {
            self.skip_spaces();
            match self.peek() {
                Some('\n' | '\r') => self.pos += 1,
                Some('#') => self.skip_comment(),
                _ => return Ok(()),
            }
        }
    }

    fn skip_comment(&mut self) {
        while let Some(c) = self.peek() {
            if c == '\n' {
                break;
            }
            self.pos += 1;
        }
    }

    /// After a statement: only spaces, an optional comment, then a newline or the end.
    fn end_of_line(&mut self) -> Result<(), String> {
        self.skip_spaces();
        if self.peek() == Some('#') {
            self.skip_comment();
        }
        match self.peek() {
            None => Ok(()),
            Some('\n' | '\r') => Ok(()),
            Some(c) => Err(format!("unexpected {c:?} after a statement at character {}", self.pos)),
        }
    }

    /// A dotted key: bare or quoted segments separated by dots.
    fn key_path(&mut self) -> Result<Vec<String>, String> {
        let mut keys = vec![self.key_segment()?];
        loop {
            self.skip_spaces();
            if !self.eat_if('.') {
                return Ok(keys);
            }
            self.skip_spaces();
            keys.push(self.key_segment()?);
        }
    }

    fn key_segment(&mut self) -> Result<String, String> {
        match self.peek() {
            Some('"') => self.basic_string(),
            Some('\'') => self.literal_string(),
            _ => {
                let start = self.pos;
                while matches!(self.peek(), Some(c) if c.is_ascii_alphanumeric() || c == '_' || c == '-') {
                    self.pos += 1;
                }
                if self.pos == start {
                    return Err(format!("expected a key at character {start}"));
                }
                Ok(self.chars[start..self.pos].iter().collect())
            }
        }
    }

    fn value(&mut self) -> Result<Value, String> {
        match self.peek() {
            Some('"') => {
                if self.starts_with("\"\"\"") {
                    self.multiline_basic().map(Value::Str)
                } else {
                    self.basic_string().map(Value::Str)
                }
            }
            Some('\'') => {
                if self.starts_with("'''") {
                    self.multiline_literal().map(Value::Str)
                } else {
                    self.literal_string().map(Value::Str)
                }
            }
            Some('[') => self.array(),
            Some('{') => self.inline_table(),
            Some(_) => self.scalar(),
            None => Err("a value is missing at the end of the file".into()),
        }
    }

    fn starts_with(&self, text: &str) -> bool {
        text.chars().enumerate().all(|(i, c)| self.chars.get(self.pos + i) == Some(&c))
    }

    fn scalar(&mut self) -> Result<Value, String> {
        let start = self.pos;
        while matches!(self.peek(), Some(c) if c.is_ascii_alphanumeric() || "+-_.:".contains(c)) {
            self.pos += 1;
        }
        let text: String = self.chars[start..self.pos].iter().collect();
        let plausible = text == "true"
            || text == "false"
            || text == "inf"
            || text == "nan"
            || text.starts_with(|c: char| c.is_ascii_digit() || c == '+' || c == '-');
        if text.is_empty() || !plausible {
            return Err(format!("unrecognised value {text:?} at character {start}"));
        }
        Ok(Value::Scalar(text))
    }

    fn basic_string(&mut self) -> Result<String, String> {
        self.expect('"')?;
        let mut out = String::new();
        loop {
            match self.bump() {
                None | Some('\n') | Some('\r') => return Err("a basic string is not closed on its line".into()),
                Some('"') => return Ok(out),
                Some('\\') => out.push(self.escape()?),
                Some(c) => out.push(c),
            }
        }
    }

    fn escape(&mut self) -> Result<char, String> {
        let c = self.bump().ok_or("an escape is cut off")?;
        let hex = |n: usize, p: &mut Parser| -> Result<char, String> {
            let digits: String = (0..n).filter_map(|_| p.bump()).collect();
            u32::from_str_radix(&digits, 16)
                .ok()
                .and_then(char::from_u32)
                .ok_or_else(|| format!("bad unicode escape \\{digits}"))
        };
        Ok(match c {
            'b' => '\u{8}',
            't' => '\t',
            'n' => '\n',
            'f' => '\u{c}',
            'r' => '\r',
            '"' => '"',
            '\\' => '\\',
            'u' => hex(4, self)?,
            'U' => hex(8, self)?,
            other => return Err(format!("unknown escape \\{other}")),
        })
    }

    fn literal_string(&mut self) -> Result<String, String> {
        self.expect('\'')?;
        let start = self.pos;
        while !matches!(self.peek(), None | Some('\n') | Some('\r') | Some('\'')) {
            self.pos += 1;
        }
        let text: String = self.chars[start..self.pos].iter().collect();
        self.expect('\'').map_err(|_| "a literal string is not closed on its line".to_string())?;
        Ok(text)
    }

    fn multiline_basic(&mut self) -> Result<String, String> {
        self.pos += 3;
        self.eat_if('\n');
        let mut out = String::new();
        loop {
            if self.at_end() {
                return Err("a multi-line string is not closed".into());
            }
            if self.starts_with("\"\"\"") {
                self.pos += 3;
                return Ok(out);
            }
            match self.bump() {
                Some('\\') => {
                    if matches!(self.peek(), Some('\n' | '\r' | ' ' | '\t')) {
                        while matches!(self.peek(), Some('\n' | '\r' | ' ' | '\t')) {
                            self.pos += 1;
                        }
                    } else {
                        out.push(self.escape()?);
                    }
                }
                Some(c) => out.push(c),
                None => return Err("a multi-line string is not closed".into()),
            }
        }
    }

    fn multiline_literal(&mut self) -> Result<String, String> {
        self.pos += 3;
        self.eat_if('\n');
        let mut out = String::new();
        loop {
            if self.at_end() {
                return Err("a multi-line literal string is not closed".into());
            }
            if self.starts_with("'''") {
                self.pos += 3;
                return Ok(out);
            }
            if let Some(c) = self.bump() {
                out.push(c);
            }
        }
    }

    fn array(&mut self) -> Result<Value, String> {
        self.expect('[')?;
        let mut items = Vec::new();
        loop {
            self.skip_blank_lines()?;
            if self.eat_if(']') {
                return Ok(Value::Array(items));
            }
            items.push(self.value()?);
            self.skip_blank_lines()?;
            if self.eat_if(',') {
                continue;
            }
            self.expect(']')?;
            return Ok(Value::Array(items));
        }
    }

    fn inline_table(&mut self) -> Result<Value, String> {
        self.expect('{')?;
        let mut table = Table::new();
        self.skip_spaces();
        if self.eat_if('}') {
            return Ok(Value::Table(table));
        }
        loop {
            self.skip_spaces();
            let keys = self.key_path()?;
            self.skip_spaces();
            self.expect('=')?;
            self.skip_spaces();
            let value = self.value()?;
            insert_dotted(&mut table, &keys, value)?;
            self.skip_spaces();
            if self.eat_if(',') {
                continue;
            }
            self.expect('}')?;
            return Ok(Value::Table(table));
        }
    }
}
