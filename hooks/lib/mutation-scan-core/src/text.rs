//! One line's text indexed by character, as Python indexes a str. A span of the masked text is a span of the raw
//! text too (mask replaces one character with one character), so every span is in character indices; the byte
//! offsets are only used to hand the text to the regex crate.

/// A string with its characters and the byte offset of each character boundary.
pub struct Text {
    pub chars: Vec<char>,
    pub string: String,
    /// `bytes[i]` is the byte offset of character `i`; `bytes[len]` is the byte length of the string.
    bytes: Vec<usize>,
}

impl Text {
    pub fn new(text: &str) -> Text {
        let mut bytes: Vec<usize> = text.char_indices().map(|(offset, _)| offset).collect();
        bytes.push(text.len());
        Text {
            chars: text.chars().collect(),
            string: text.to_string(),
            bytes,
        }
    }

    /// The number of characters.
    pub fn char_len(&self) -> usize {
        self.chars.len()
    }

    /// The byte offset of character index `index` (`index` may be `len()`).
    pub fn byte(&self, index: usize) -> usize {
        self.bytes[index]
    }

    /// The character index of a byte offset that is a character boundary (a regex match always is one).
    pub fn index_of_byte(&self, byte: usize) -> usize {
        self.bytes.binary_search(&byte).unwrap_or_else(|next| next)
    }

    /// The characters `start..end` (clamped to the text).
    pub fn slice(&self, start: usize, end: usize) -> String {
        self.chars[start.min(self.char_len())..end.min(self.char_len())].iter().collect()
    }

    /// The text with characters `start..end` replaced by `with` (Python `line[:start] + with + line[end:]`).
    pub fn replaced(&self, start: usize, end: usize, with: &str) -> String {
        let end = end.clamp(start.min(self.char_len()), self.char_len());
        format!("{}{}{}", self.slice(0, start), with, self.slice(end, self.char_len()))
    }
}
