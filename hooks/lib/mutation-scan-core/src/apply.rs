//! The mutant written into a file of a scratch copy. The plan's line is replaced by the mutant's text, its line ending kept. A file whose line is not the
//! plan's original line has changed since the plan: that is an error, never a mutant of some other line.

use crate::mutant::Mutant;

/// `text` with the mutant's line (1-based) replaced by the mutant's text.
pub fn apply(text: &str, mutant: &Mutant) -> Result<String, String> {
    let lines: Vec<&str> = text.split_inclusive('\n').collect();
    let index = mutant
        .line
        .checked_sub(1)
        .filter(|index| *index < lines.len())
        .ok_or_else(|| format!("{}:{} is past the end of the file", mutant.file, mutant.line))?;
    let (content, ending) = split_ending(lines[index]);
    if content != mutant.original {
        return Err(format!("{}:{} is not the plan's original line: the file changed since the plan", mutant.file, mutant.line));
    }
    let mut out = String::with_capacity(text.len() + mutant.mutated.len());
    for (position, line) in lines.iter().enumerate() {
        if position == index {
            out.push_str(&mutant.mutated);
            out.push_str(ending);
        } else {
            out.push_str(line);
        }
    }
    Ok(out)
}

/// A line's text and its line ending ("\r\n", "\n" or none for a last line).
fn split_ending(line: &str) -> (&str, &str) {
    if let Some(content) = line.strip_suffix("\r\n") {
        (content, "\r\n")
    } else if let Some(content) = line.strip_suffix('\n') {
        (content, "\n")
    } else {
        (line, "")
    }
}
