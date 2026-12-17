//! The process-level input the CLI shell provides: where the Claude home is.

use std::path::PathBuf;
use std::sync::OnceLock;

use super::error::{Error, Result};

/// The shell's input: the Claude home location.
pub struct Host {
    pub home: fn() -> std::result::Result<PathBuf, String>,
}

static HOST: OnceLock<Host> = OnceLock::new();

/// Installs the shell's inputs; the first call wins.
pub fn install(host: Host) {
    let _ = HOST.set(host);
}

fn host() -> &'static Host {
    HOST.get().expect("the CLI shell installs the host before a run")
}

pub(crate) fn home_root() -> Result<PathBuf> {
    (host().home)().map_err(Error::Config)
}
