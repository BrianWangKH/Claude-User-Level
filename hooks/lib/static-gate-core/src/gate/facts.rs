//! The `--facts FILE` output: for each changed file the check analysed, its changed lines and the functions the
//! CCN rule read now and on the base, and whether the guard file names it (guard.rs).

use super::*;

use crate::markers::{marked_lines, marker_occurrences};

/// Fills each analysed file's marked lines and marker occurrences from the text the CCN rule read (Evaluation.texts) and
/// its language profile. Runs only on the `--facts` path. The error names the file.
pub(crate) fn attach_marked_lines(run: &mut GateRun, e: &Evaluation) -> std::result::Result<(), String> {
    for file in &mut run.files {
        let text = e
            .texts
            .get(&file.path)
            .ok_or_else(|| format!("{}: no text was read for it", file.path))?;
        let profile = e
            .langs
            .get(&file.language)
            .ok_or_else(|| format!("{}: missing language profile: {}", file.path, file.language))?;
        file.marked_lines = marked_lines(text, profile)
            .map_err(|error| format!("{}: {error}", file.path))?;
        file.markers = marker_occurrences(text, profile)
            .map_err(|error| format!("{}: {error}", file.path))?;
    }
    Ok(())
}

/// Writes the facts of the analysed files to `path` as one JSON document.
pub(crate) fn write_facts(path: &str, files: &[FileFacts]) -> Result<()> {
    let document = json!({"files": files.iter().map(file_json).collect::<Vec<_>>()});
    fs::write(path, format!("{document}\n"))
        .map_err(|error| Error::Config(format!("can't write facts file {path}: {error}")))
}

fn file_json(file: &FileFacts) -> Value {
    json!({
        "path": file.path,
        "language": file.language,
        "changed_lines": file.changed_lines.iter().collect::<Vec<_>>(),
        "marked_lines": file.marked_lines.iter().collect::<Vec<_>>(),
        "guarded": file.guarded,
        "markers": file.markers.iter().map(|m| json!({
            "line": m.line,
            "has_reason": m.has_reason,
        })).collect::<Vec<_>>(),
        "functions_now": file.functions_now.iter().map(|f| json!({
            "name": f.name,
            "ccn": f.ccn,
            "start_line": f.start_line,
            "end_line": f.end_line,
        })).collect::<Vec<_>>(),
        "functions_base": file.functions_base.iter().map(|f| json!({
            "name": f.name,
            "ccn": f.ccn,
        })).collect::<Vec<_>>(),
    })
}
