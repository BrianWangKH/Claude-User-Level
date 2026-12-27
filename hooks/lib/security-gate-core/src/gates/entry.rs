//! One entry of the file system, held open while the gate reads it. Its kind and its content come from the same
//! object: the entry is opened without following a link (`O_PATH`, `O_NOFOLLOW`), its kind is read from that
//! descriptor, and its content or its children are read through that descriptor. So an entry that is swapped during a
//! scan (a file for a link, a directory for a link) never leads the gate to another file.
//!
//! A path is opened one component at a time, each relative to the directory held open before it. A link at the end of
//! the path is an entry of its own, and its content is its text (where it points), the bytes git stores for it. A link
//! anywhere else is refused. No link is ever followed.

use std::ffi::{OsStr, OsString};
use std::fs::{self, File, Metadata, OpenOptions};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};

/// `open(2)` flags, Linux values on x86-64: `O_PATH` opens the entry itself without reading it (a link too, a fifo
/// without waiting), `O_NOFOLLOW` never follows a link, `O_NONBLOCK` never waits for the other end of a fifo.
const O_PATH: i32 = 0o10_000_000;
const O_NOFOLLOW: i32 = 0o400_000;
const O_NONBLOCK: i32 = 0o4_000;

/// What an entry is.
#[derive(Debug, PartialEq, Eq)]
pub enum Kind {
    File,
    Directory,
    /// A symlink, with its text.
    Link(Vec<u8>),
    /// A socket, a fifo or a device: its content can't be read safely.
    Special,
}

/// What tells one state of an entry from another: the object (device and inode), its size, and the time its content or
/// its name last changed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Identity {
    device: u64,
    inode: u64,
    size: u64,
    changed: (i64, i64),
}

impl Identity {
    fn of(meta: &Metadata) -> Identity {
        Identity {
            device: meta.dev(),
            inode: meta.ino(),
            size: meta.size(),
            changed: (meta.ctime(), meta.ctime_nsec()),
        }
    }

    #[must_use]
    pub fn size(&self) -> u64 {
        self.size
    }
}

/// An open entry: `path` is the one the caller knows it by, used in messages only.
pub struct Entry {
    held: File,
    path: PathBuf,
    kind: Kind,
    identity: Identity,
}

impl Entry {
    /// Opens the entry at `path`, component by component.
    ///
    /// # Errors
    ///
    /// A link in any component but the last (`link/` and `link/.` name what is behind the link, so they count as such),
    /// a component that is missing or can't be opened, or an entry that changes while it is opened.
    pub fn open(path: &Path) -> Result<Entry, String> {
        let start = if path.is_absolute() { "/" } else { "." };
        let mut entry = Entry::at(Path::new(start), path)?;
        let mut walked = PathBuf::new();
        for component in path.components() {
            walked.push(component);
            let name = match component {
                Component::Normal(name) => name,
                Component::ParentDir => OsStr::new(".."),
                Component::RootDir | Component::CurDir | Component::Prefix(_) => continue,
            };
            entry.refuse_link(path)?;
            entry = Entry::at(&entry.place_of(name), path)?;
            entry.path.clone_from(&walked);
        }
        if names_a_directory(path) {
            entry.refuse_link(path)?;
            if entry.kind != Kind::Directory {
                return Err(format!("{} can't be read (it is not a directory)", path.display()));
            }
        }
        entry.path = path.to_path_buf();
        Ok(entry)
    }

    /// Opens the entry `name` of this directory.
    ///
    /// # Errors
    ///
    /// The entry is missing, can't be opened, or changes while it is opened.
    pub fn child(&self, name: &OsStr) -> Result<Entry, String> {
        Entry::at(&self.place_of(name), &self.path.join(name))
    }

    /// Opens what is at `place` now, a link itself included. `path` names it in messages.
    fn at(place: &Path, path: &Path) -> Result<Entry, String> {
        let held = open_unfollowed(place).map_err(|e| unreadable(path, &e))?;
        let meta = held.metadata().map_err(|e| unreadable(path, &e))?;
        let kind = if meta.is_file() {
            Kind::File
        } else if meta.is_dir() {
            Kind::Directory
        } else if meta.is_symlink() {
            Kind::Link(link_text(&held, place, path)?)
        } else {
            Kind::Special
        };
        Ok(Entry { held, path: path.to_path_buf(), kind, identity: Identity::of(&meta) })
    }

    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }

    #[must_use]
    pub fn kind(&self) -> &Kind {
        &self.kind
    }

    #[must_use]
    pub fn identity(&self) -> Identity {
        self.identity
    }

    /// The names in this directory, sorted.
    ///
    /// # Errors
    ///
    /// The directory can't be listed.
    pub fn names(&self) -> Result<Vec<OsString>, String> {
        let unlisted = |e: io::Error| format!("{} can't be listed ({e})", self.path.display());
        let mut names = fs::read_dir(descriptor_path(&self.held))
            .map_err(unlisted)?
            .map(|entry| entry.map(|entry| entry.file_name()))
            .collect::<io::Result<Vec<OsString>>>()
            .map_err(unlisted)?;
        names.sort();
        Ok(names)
    }

    /// This regular file, open for reading: the held object, whatever is at its path now.
    ///
    /// # Errors
    ///
    /// The file can't be opened for reading.
    pub fn reader(&self) -> Result<File, String> {
        OpenOptions::new()
            .read(true)
            .custom_flags(O_NONBLOCK)
            .open(descriptor_path(&self.held))
            .map_err(|e| unreadable(&self.path, &e))
    }

    /// Fails when the held object is no longer in the state it was opened in.
    ///
    /// # Errors
    ///
    /// The object changed, or its state can't be read.
    pub fn check_unchanged(&self) -> Result<(), String> {
        let meta = self.held.metadata().map_err(|e| unreadable(&self.path, &e))?;
        if Identity::of(&meta) == self.identity {
            Ok(())
        } else {
            Err(changed(&self.path))
        }
    }

    /// The error of a link that is not the last component of the path `given`.
    fn refuse_link(&self, given: &Path) -> Result<(), String> {
        match self.kind {
            Kind::Link(_) => Err(format!(
                "{} goes through a symlink ({}): links are not followed",
                given.display(),
                self.path.display()
            )),
            _ => Ok(()),
        }
    }

    /// The entry `name` of this directory, reached through the held descriptor and not through the directory's path.
    fn place_of(&self, name: &OsStr) -> PathBuf {
        descriptor_path(&self.held).join(name)
    }
}

/// The text of the link that `held` holds open and that was opened at `place`. The text can only be read by name, so
/// the name must still lead to the held link afterwards, unchanged: a renamed or replaced link has another inode or
/// another change time. Whatever is at the name meanwhile, only a link's text is read, never a file.
///
/// # Errors
///
/// The name no longer leads to the held link.
pub fn link_text(held: &File, place: &Path, path: &Path) -> Result<Vec<u8>, String> {
    let gone = |_: io::Error| changed(path);
    let text = fs::read_link(place).map_err(gone)?.into_os_string().into_vec();
    let before = Identity::of(&held.metadata().map_err(gone)?);
    let after = Identity::of(&open_unfollowed(place).and_then(|now| now.metadata()).map_err(gone)?);
    if before == after && text.len() as u64 == before.size {
        Ok(text)
    } else {
        Err(changed(path))
    }
}

/// Opens what is at `place` itself, without reading it and without following a link in the last component.
///
/// # Errors
///
/// Nothing is there, or a directory on the way can't be searched.
pub fn open_unfollowed(place: &Path) -> io::Result<File> {
    OpenOptions::new().read(true).custom_flags(O_PATH | O_NOFOLLOW).open(place)
}

/// The message of an entry that is not in the state it was in before.
#[must_use]
pub fn changed(path: &Path) -> String {
    format!("{} changed while it was being read", path.display())
}

fn unreadable(path: &Path, error: &io::Error) -> String {
    match error.kind() {
        io::ErrorKind::NotFound => format!("{} does not exist", path.display()),
        _ => format!("{} can't be read ({error})", path.display()),
    }
}

/// The name the kernel gives an open descriptor of this process: it leads to the held object itself.
fn descriptor_path(held: &File) -> PathBuf {
    PathBuf::from(format!("/proc/self/fd/{}", held.as_raw_fd()))
}

/// Whether the spelling itself asks for a directory: `x/` and `x/.` are what is behind `x`. (`Path::components` drops
/// both endings.)
fn names_a_directory(path: &Path) -> bool {
    let bytes = path.as_os_str().as_bytes();
    bytes.ends_with(b"/") || bytes.ends_with(b"/.")
}
