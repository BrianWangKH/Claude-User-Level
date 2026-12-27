//! What shows that a sandboxed command ran: bwrap's own report (`--json-status-fd`, the twin of `qg_common.BwrapStatus`).
//! bwrap 0.9.0 writes `{ "exit-code": N }` only when its exec of the command succeeded and the command ended. Every failure
//! before that (namespaces, mounts, the user namespace limit, the filter, the exec itself) and a bwrap that is killed leave it
//! out. The sandbox's side closes the descriptor before anything else, so the command can't write the report. The text of the
//! output can't show it: a bwrap that the command itself starts and that is refused prints the same message.

use crate::seccomp::unlinked_file;
use serde_json::Value;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom};
use std::path::Path;

/// The member of the report's last object that holds the command's exit code.
const EXIT_CODE: &str = "exit-code";

/// The report of one bwrap run, in an unlinked file.
pub struct BwrapStatus(File);

impl BwrapStatus {
    /// An empty report; its file has no name left under `dir`.
    ///
    /// # Errors
    ///
    /// Returns an `io::Error` when the file can't be created or unlinked.
    pub fn create(dir: &Path) -> io::Result<BwrapStatus> {
        unlinked_file(dir, "bwrap-status", &[]).map(BwrapStatus)
    }

    /// The file bwrap writes to.
    #[must_use]
    pub fn file(&self) -> &File {
        &self.0
    }

    /// Whether bwrap, which has ended, reported the end of the command. A report that can't be read says no.
    #[must_use]
    pub fn command_ended(&self) -> bool {
        let mut file: &File = &self.0;
        let mut text = String::new();
        let read = file.seek(SeekFrom::Start(0)).and_then(|_| file.read_to_string(&mut text));
        read.is_ok() && ended(&text)
    }
}

/// Whether the report has an exit code: one JSON object a line, whose other members and other objects mean nothing here
/// (`man bwrap`). A line that is no JSON ends the reading: what follows a broken line is not trusted.
fn ended(text: &str) -> bool {
    text.lines()
        .map_while(|line| serde_json::from_str::<Value>(line).ok())
        .any(|report| report.get(EXIT_CODE).is_some_and(Value::is_i64))
}

/// bwrap's argv with `--json-status-fd FD` after bwrap's path, where `qg_common.sandboxArgv` has it.
#[must_use]
pub fn with_status_argv(mut argv: Vec<String>, fd: i32) -> Vec<String> {
    let at = argv.len().min(1);
    argv.splice(at..at, ["--json-status-fd".to_string(), fd.to_string()]);
    argv
}

#[cfg(test)]
mod tests {
    use super::ended;

    #[test]
    fn only_a_readable_exit_code_shows_that_the_command_ran() {
        for (text, expected) in [
            ("", false),
            ("{ \"child-pid\": 5 }\n", false),
            ("{ \"child-pid\": 5 }\n{ \"exit-code\": 0 }\n", true),
            ("{ \"child-pid\": 5, \"net-namespace\": 4026532 }\n{ \"later\": \"member\" }\n{ \"exit-code\": 137, \"more\": 1 }\n", true),
            ("{ \"child-pid\": 5 }\n{ \"exit-c", false),
            ("{ \"child-pid\": 5 }\nnot json\n{ \"exit-code\": 0 }\n", false),
            ("{ \"exit-code\": \"0\" }\n", false),
            ("[\"exit-code\"]\n", false),
        ] {
            assert_eq!(ended(text), expected, "{text:?}");
        }
    }
}
