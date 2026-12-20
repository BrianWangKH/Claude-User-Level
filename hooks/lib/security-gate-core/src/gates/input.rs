//! The shared input layer of the gates: it turns either input form into the files a tool scans, and a map from each file
//! back to the paths (and commits) it came from. Form `--path`: every regular file under each given path (a file, or a
//! directory tree, never through a link), each numbered and reported under its original path, plus one numbered
//! file-names listing per given path. Form `--repo` `--range`: every blob a commit of the range adds or changes (each
//! distinct blob once), the raw object of every enumerated commit (gitleaks only, `with_commits`), and one names listing
//! of every distinct path those commits add or change. Every input is copied into the scratch directory, read as it is,
//! with the caps checked before the first copy and git run in an isolated environment (no hooks, no replacement objects,
//! no index or worktree). A shallow repository is refused. Problems stop the materialisation before any tool runs.

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

use super::invoke_to_file;
use crate::report::{Finding, Report, Status};
use crate::{validate, Context};

/// One input form of a gate call.
pub enum Input<'a> {
    /// The given paths: files, or directory trees walked in name order.
    Paths(&'a [PathBuf]),
    /// A commit range `<a>..<b>` or a single rev (all history reachable from it), in the repository at `repo`.
    Range { repo: &'a Path, range: &'a str },
}

/// Materialises `input` into `scan` (numbered files). `with_commits`: also the raw object of every commit of a range.
pub fn materialise(ctx: &Context, input: &Input, scan: &Path, with_commits: bool) -> Result<Materialised, String> {
    match input {
        Input::Paths(paths) => {
            if paths.is_empty() {
                return Err("no path given".into());
            }
            for path in paths.iter() {
                validate::plain_arg("path", &path.display().to_string()).and_then(|()| reject_links(path))?;
            }
            materialise_paths(ctx, paths, scan)
        }
        Input::Range { repo, range } => {
            check_range(range).and(validate::plain_arg("repo", &repo.display().to_string()))?;
            materialise_git(ctx, repo, range, scan, with_commits)
        }
    }
}

/// The path a finding of the range's file-names listing is reported under (`--repo`/`--range`).
const RANGE_NAMES: &str = "commit range file names";

/// The tree mode of a submodule entry: its content is another repository's and is not scanned.
const SUBMODULE_MODE: &str = "160000";

/// `open(2)` flags for reading a path given to `--path`, Linux values: O_NOFOLLOW makes a symlink an error (never
/// followed), O_NONBLOCK keeps a fifo from waiting for a writer (the file type is checked after the open).
const O_NOFOLLOW: i32 = 0o400000;

const O_NONBLOCK: i32 = 0o4000;

/// Environment of every git call: no system or global configuration, no replacement objects, no grafts (a
/// `.git/info/grafts` file would rewrite the history scanned), no lazy fetch of missing objects (a partial clone's
/// promisor remote, and the helpers the repository configures for it, never run: a missing object is an error), no
/// prompts.
const GIT_ENV: [(&str, &str); 6] = [
    ("GIT_CONFIG_NOSYSTEM", "1"),
    ("GIT_CONFIG_GLOBAL", "/dev/null"),
    ("GIT_NO_REPLACE_OBJECTS", "1"),
    ("GIT_GRAFT_FILE", "/dev/null"),
    ("GIT_NO_LAZY_FETCH", "1"),
    ("GIT_TERMINAL_PROMPT", "0"),
];

/// Where one materialised file came from: its commit (git mode) and its path in the tree, the repository or the
/// caller's paths (a commit object has the path `commit <sha>`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Origin {
    pub commit: Option<String>,
    pub path: String,
}

/// What a materialise step wrote: the origins by file number, and problems (content that is not scanned).
pub struct Materialised {
    pub origins: Vec<Vec<Origin>>,
    pub problems: Vec<String>,
    /// How many of the last origins are file-name listings (the names of the input, scanned by gitleaks only).
    pub listings: usize,
}

/// The materialisation caps from config. Exceeding one is an error: the gate never scans a cut-off part.
struct Caps {
    files: u64,
    bytes: u64,
}

impl Caps {
    fn of(ctx: &Context) -> Caps {
        Caps {
            files: ctx.config.materialise_max_count(),
            bytes: ctx.config.materialise_max_bytes(),
        }
    }

    fn files(&self, count: usize) -> Result<(), String> {
        if count as u64 > self.files {
            return Err(format!(
                "more than {} files to scan (security_gate.materialise_max_count)",
                self.files
            ));
        }
        Ok(())
    }

    fn bytes(&self, total: u64) -> Result<(), String> {
        if total > self.bytes {
            return Err(format!(
                "more than {} bytes to scan (security_gate.materialise_max_bytes)",
                self.bytes
            ));
        }
        Ok(())
    }
}

/// The git object kinds the gate reads: a blob (file content) or a commit (its whole object).
#[derive(Clone, Copy)]
enum Kind {
    Blob,
    Commit,
}

impl Kind {
    fn name(self) -> &'static str {
        match self {
            Kind::Blob => "blob",
            Kind::Commit => "commit",
        }
    }
}

/// Writes every blob a commit of `range` adds or changes into `scan`, one file per distinct blob, in blob-id order,
/// then the raw object of every commit the range enumerates (headers included), one file each, in the order
/// `rev-list` printed them. Each blob keeps every (commit, path) it appeared at, so a finding maps back to all of
/// them. Blobs and commit objects count toward the caps together.
fn materialise_git(
    ctx: &Context,
    repo: &Path,
    range: &str,
    scan: &Path,
    with_commits: bool,
) -> Result<Materialised, String> {
    let caps = Caps::of(ctx);
    refuse_shallow(ctx, repo)?;
    let commit_ids = commits(ctx, repo, range)?;
    let mut problems = Vec::new();
    let mut blobs: BTreeMap<String, Vec<Origin>> = BTreeMap::new();
    let mut names: BTreeSet<String> = BTreeSet::new();
    for commit in &commit_ids {
        for entry in raw_entries(ctx, repo, commit)? {
            if entry.mode == SUBMODULE_MODE {
                problems.push(format!(
                    "{} at commit {commit} is a submodule: its content is not scanned",
                    entry.path
                ));
                continue;
            }
            names.insert(entry.path.clone());
            let origins = blobs.entry(entry.blob).or_default();
            let origin = Origin {
                commit: Some(commit.clone()),
                path: entry.path,
            };
            if !origins.contains(&origin) {
                origins.push(origin);
            }
        }
    }
    if !problems.is_empty() {
        return Ok(Materialised {
            origins: vec![],
            problems,
            listings: 0,
        });
    }
    let ids: Vec<String> = blobs.keys().cloned().collect();
    // The file names of the range (every path the enumerated commits add or change, one per line) are one more file.
    let listing: String = names.iter().map(|name| format!("{name}\n")).collect();
    let objects: &[String] = if with_commits { &commit_ids } else { &[] };
    caps.files(ids.len() + objects.len() + 1)?;
    let total = object_sizes(ctx, repo, &ids, Kind::Blob, &caps, 0)?;
    let total = object_sizes(ctx, repo, objects, Kind::Commit, &caps, total)?;
    caps.bytes(total.saturating_add(listing.len() as u64))?;
    write_objects(ctx, repo, &ids, Kind::Blob, scan, 0)?;
    write_objects(ctx, repo, objects, Kind::Commit, scan, ids.len())?;
    let names_number = ids.len() + objects.len();
    fs::write(scan.join(names_number.to_string()), listing).map_err(|e| format!("can't create a scan file ({e})"))?;
    let mut origins: Vec<Vec<Origin>> = blobs.into_values().collect();
    origins.extend(objects.iter().map(|commit| {
        vec![Origin {
            commit: Some(commit.clone()),
            path: format!("commit {commit}"),
        }]
    }));
    origins.push(vec![Origin {
        commit: None,
        path: RANGE_NAMES.into(),
    }]);
    Ok(Materialised {
        origins,
        problems,
        listings: 1,
    })
}

/// A shallow repository has history cut off at its boundary commits, so a range can look clean while the commits that
/// added a secret are missing: refused (error), never scanned as if complete.
fn refuse_shallow(ctx: &Context, repo: &Path) -> Result<(), String> {
    let bytes = git_bytes(ctx, repo, &["rev-parse", "--is-shallow-repository"], "shallow")?;
    match bytes.as_slice() {
        b"false\n" => Ok(()),
        b"true\n" => Err("the repository is shallow: its history is cut off, so the range can't be scanned in full".into()),
        _ => Err("git rev-parse --is-shallow-repository printed no true or false".into()),
    }
}

/// The commits of `range` (`rev-list`: every commit reachable from its end and not from its start, or for a single
/// rev every commit reachable from it; merges are walked through all their parents, never `--first-parent`).
fn commits(ctx: &Context, repo: &Path, range: &str) -> Result<Vec<String>, String> {
    // `--end-of-options` (git 2.24 or later): a range that starts with `-` is never read as an option, even if the
    // validation above were ever loosened.
    let bytes = git_bytes(ctx, repo, &["rev-list", "--end-of-options", range], "rev-list")?;
    let text = String::from_utf8(bytes).map_err(|_| "git rev-list printed no ASCII ids".to_string())?;
    text.lines()
        .map(|line| {
            if line.len() >= 40 && line.bytes().all(|b| b.is_ascii_hexdigit()) {
                Ok(line.to_string())
            } else {
                Err(format!("git rev-list printed {line:?}, not a commit id"))
            }
        })
        .collect()
}

/// One changed file of a commit: its tree mode, the blob it has after the commit, and its path.
struct RawEntry {
    mode: String,
    blob: String,
    path: String,
}

/// The files a commit adds or changes, against each of its parents (`-m`; a root commit against nothing). Deletes
/// are left out, and renames are not detected (a rename is a delete and an add, so the new path is scanned).
fn raw_entries(ctx: &Context, repo: &Path, commit: &str) -> Result<Vec<RawEntry>, String> {
    let args = [
        "diff-tree",
        "-r",
        "-z",
        "--raw",
        "--no-renames",
        "--diff-filter=d",
        "-m",
        "--no-abbrev",
        "--no-commit-id",
        "--root",
        commit,
    ];
    let bytes = git_bytes(ctx, repo, &args, "diff-tree")?;
    parse_raw(&bytes).map_err(|problem| format!("commit {commit}: {problem}"))
}

/// Parses `-z --raw` output: each entry is `:<src mode> <dst mode> <src id> <dst id> <status>` NUL `<path>` NUL.
fn parse_raw(bytes: &[u8]) -> Result<Vec<RawEntry>, String> {
    let mut fields = bytes.split(|byte| *byte == 0);
    let mut entries = Vec::new();
    while let Some(meta) = fields.next() {
        if meta.is_empty() {
            continue;
        }
        let meta = std::str::from_utf8(meta).map_err(|_| "a raw entry is not ASCII".to_string())?;
        let meta = meta
            .strip_prefix(':')
            .ok_or_else(|| "a raw entry does not start with ':'".to_string())?;
        let parts: Vec<&str> = meta.split(' ').collect();
        let (mode, blob, status) = match parts.as_slice() {
            [_, mode, _, blob, status] => (*mode, *blob, *status),
            _ => return Err(format!("a raw entry has {} fields, not 5", parts.len())),
        };
        if !matches!(status, "A" | "M" | "T") {
            return Err(format!("a raw entry has status {status:?}, which the gate does not expect"));
        }
        if !(blob.len() >= 40 && blob.bytes().all(|b| b.is_ascii_hexdigit())) {
            return Err("a raw entry has no blob id".into());
        }
        let path = fields.next().ok_or_else(|| "a raw entry has no path".to_string())?;
        entries.push(RawEntry {
            mode: mode.to_string(),
            blob: blob.to_string(),
            path: String::from_utf8_lossy(path).into_owned(),
        });
    }
    Ok(entries)
}

/// The size of one header line of `git cat-file` (`<oid> <type> <size>`) for `id`, when it is an object of `kind`.
fn header_size(header: &str, id: &str, kind: Kind) -> Option<u64> {
    let parts: Vec<&str> = header.split(' ').collect();
    match parts.as_slice() {
        [oid, ty, size] if *oid == id && *ty == kind.name() => size.parse::<u64>().ok(),
        _ => None,
    }
}

/// Adds the sizes of `ids` (objects of `kind`, from `git cat-file --batch-check`) to `total`: every id must be an
/// object of that kind, and the running total within the byte cap. Returns the new total.
fn object_sizes(
    ctx: &Context,
    repo: &Path,
    ids: &[String],
    kind: Kind,
    caps: &Caps,
    mut total: u64,
) -> Result<u64, String> {
    if ids.is_empty() {
        return Ok(total);
    }
    let input = format!("{}\n", ids.join("\n"));
    let bytes = git_bytes_with(ctx, repo, &["cat-file", "--batch-check"], Some(input.as_bytes()), "sizes")?;
    let text = String::from_utf8_lossy(&bytes).into_owned();
    let lines: Vec<&str> = text.lines().collect();
    if lines.len() != ids.len() {
        return Err(format!(
            "git cat-file listed {} objects for {} {}s",
            lines.len(),
            ids.len(),
            kind.name()
        ));
    }
    for (id, line) in ids.iter().zip(lines) {
        let size = header_size(line, id, kind).ok_or_else(|| {
            format!("git cat-file can't read {} {id} as a {} ({line})", kind.name(), kind.name())
        })?;
        total = total
            .checked_add(size)
            .ok_or_else(|| "the sizes overflow the byte count".to_string())?;
        caps.bytes(total)?;
    }
    Ok(total)
}

/// Writes the objects of `kind` that `git cat-file --batch` prints for `ids`, as numbered files from `first` on, in the
/// order of `ids`. Each object is copied byte for byte: no filters, no text conversion, and a commit object whole
/// (its headers, gpgsig and extra headers included, then its message).
fn write_objects(
    ctx: &Context,
    repo: &Path,
    ids: &[String],
    kind: Kind,
    scan: &Path,
    first: usize,
) -> Result<(), String> {
    if ids.is_empty() {
        return Ok(());
    }
    let input = format!("{}\n", ids.join("\n"));
    let raw = ctx.scratch.join("git-objects.bin");
    let result = git_to_file(ctx, repo, &["cat-file", "--batch"], Some(input.as_bytes()), &raw)
        .and_then(|()| split_objects(&raw, ids, kind, scan, first));
    let _ = fs::remove_file(&raw);
    result
}

fn split_objects(raw: &Path, ids: &[String], kind: Kind, scan: &Path, first: usize) -> Result<(), String> {
    let file = File::open(raw).map_err(|e| format!("can't read {} ({e})", raw.display()))?;
    let mut reader = BufReader::new(file);
    for (index, id) in ids.iter().enumerate() {
        let mut header = Vec::new();
        reader
            .read_until(b'\n', &mut header)
            .map_err(|e| format!("can't read git's output ({e})"))?;
        let text = String::from_utf8_lossy(&header).trim_end_matches('\n').to_string();
        let size = header_size(&text, id, kind).ok_or_else(|| {
            format!("git cat-file's output for {} {id} is not that {}", kind.name(), kind.name())
        })?;
        let mut out = File::create(scan.join((first + index).to_string()))
            .map_err(|e| format!("can't create a scan file ({e})"))?;
        let copied = io::copy(&mut (&mut reader).take(size), &mut out)
            .map_err(|e| format!("can't copy {} {id} ({e})", kind.name()))?;
        if copied != size {
            return Err(format!("git cat-file's output for {} {id} is cut short", kind.name()));
        }
        let mut newline = [0u8; 1];
        reader
            .read_exact(&mut newline)
            .map_err(|e| format!("git cat-file's output for {} {id} is cut short ({e})", kind.name()))?;
        if newline[0] != b'\n' {
            return Err(format!("git cat-file's output for {} {id} has no line end", kind.name()));
        }
    }
    Ok(())
}

/// One regular file to materialise: where it is read, its path for the report, and its size when it was walked.
struct Source {
    read: PathBuf,
    original: PathBuf,
    size: u64,
}

/// Walks every given path into the flat copy: the regular files, each numbered and reported under its original path.
/// Each given path also gets one extra numbered file listing the original paths of its files, one per line, reported as
/// `<given path> file names`: the file names are scanned too (a secret in a name is a leak), so a finding there is
/// reported on that line. The walk and the caps (names files included) are checked before the first copy, so a refused
/// run writes nothing.
fn materialise_paths(ctx: &Context, paths: &[PathBuf], scan: &Path) -> Result<Materialised, String> {
    let caps = Caps::of(ctx);
    let mut walk = Walk {
        caps: &caps,
        sources: Vec::new(),
        total: 0,
    };
    let mut listings: Vec<(String, Vec<u8>)> = Vec::with_capacity(paths.len());
    for path in paths {
        let first = walk.sources.len();
        walk.collect(path, path)?;
        let listing: String = walk.sources[first..]
            .iter()
            .map(|source| format!("{}\n", source.original.display()))
            .collect();
        listings.push((format!("{} file names", path.display()), listing.into_bytes()));
    }
    let names_bytes: u64 = listings.iter().map(|(_, content)| content.len() as u64).sum();
    caps.files(walk.sources.len() + listings.len())?;
    caps.bytes(walk.total.saturating_add(names_bytes))?;
    let sources = walk.sources;
    let mut origins = Vec::with_capacity(sources.len() + listings.len());
    for (number, source) in sources.iter().enumerate() {
        copy_source(source, &scan.join(number.to_string()))?;
        origins.push(vec![Origin {
            commit: None,
            path: source.original.display().to_string(),
        }]);
    }
    let listed = listings.len();
    for (name, content) in listings {
        let number = origins.len();
        fs::write(scan.join(number.to_string()), content).map_err(|e| format!("can't create a scan file ({e})"))?;
        origins.push(vec![Origin {
            commit: None,
            path: name,
        }]);
    }
    Ok(Materialised {
        origins,
        problems: vec![],
        listings: listed,
    })
}

/// The walk state: the regular files found so far and their total size. Each file is checked against the caps as it
/// is found, so the walk stops at the first overflow (it never lists a whole tree first).
struct Walk<'a> {
    caps: &'a Caps,
    sources: Vec<Source>,
    total: u64,
}

impl Walk<'_> {
    /// Walks `path` without following links: a regular file is a source, a directory contributes its entries in name
    /// order (one directory is listed at a time). Anything else is an error: a symlink, a socket, a fifo or device, or
    /// a path that is missing or unreadable.
    fn collect(&mut self, path: &Path, original: &Path) -> Result<(), String> {
        let meta = fs::symlink_metadata(path).map_err(|e| match e.kind() {
            io::ErrorKind::NotFound => format!("{} does not exist", original.display()),
            _ => format!("{} can't be read ({e})", original.display()),
        })?;
        let kind = meta.file_type();
        if kind.is_file() {
            self.sources.push(Source {
                read: path.to_path_buf(),
                original: original.to_path_buf(),
                size: meta.len(),
            });
            self.total = self.total.saturating_add(meta.len());
            self.caps.files(self.sources.len())?;
            self.caps.bytes(self.total)
        } else if kind.is_dir() {
            let entries = fs::read_dir(path).map_err(|e| format!("{} can't be listed ({e})", original.display()))?;
            let mut names = Vec::new();
            for entry in entries {
                let entry = entry.map_err(|e| format!("{} can't be listed ({e})", original.display()))?;
                names.push(entry.file_name());
            }
            names.sort();
            for name in names {
                self.collect(&path.join(&name), &original.join(&name))?;
            }
            Ok(())
        } else {
            Err(Self::special_error(kind, original))
        }
    }

    /// The error for anything that is neither a regular file nor a directory: a symlink (never followed) or a special
    /// file (socket, fifo, device), whose content can't be read safely.
    fn special_error(kind: fs::FileType, original: &Path) -> String {
        if kind.is_symlink() {
            format!("{} is a symlink: symlinks are not followed or scanned", original.display())
        } else {
            format!(
                "{} is not a regular file or directory (a socket, fifo or device): its content can't be read safely",
                original.display()
            )
        }
    }
}

/// Refuses a given path with a symlink in any of its components (a trailing slash, `/.`, or a link in the middle
/// included): every prefix of the path is checked with `symlink_metadata`, so the walk never goes through a link.
pub fn reject_links(path: &Path) -> Result<(), String> {
    let mut prefix = PathBuf::new();
    for component in path.components() {
        prefix.push(component);
        let meta = fs::symlink_metadata(&prefix).map_err(|e| match e.kind() {
            io::ErrorKind::NotFound => format!("{} does not exist", path.display()),
            _ => format!("{} can't be read ({e})", path.display()),
        })?;
        if meta.file_type().is_symlink() {
            return Err(format!(
                "{} goes through a symlink ({}): links are not followed or scanned",
                path.display(),
                prefix.display()
            ));
        }
    }
    Ok(())
}

/// Copies one walked file into `dest`, byte for byte. The open refuses a symlink (O_NOFOLLOW) and never waits on a
/// fifo (O_NONBLOCK); the opened file must still be a regular file of the walked size, and no bytes may follow it.
fn copy_source(source: &Source, dest: &Path) -> Result<(), String> {
    let shown = source.original.display();
    let mut input = OpenOptions::new()
        .read(true)
        .custom_flags(O_NOFOLLOW | O_NONBLOCK)
        .open(&source.read)
        .map_err(|e| format!("{shown} can't be read ({e})"))?;
    let meta = input.metadata().map_err(|e| format!("{shown} can't be read ({e})"))?;
    if !meta.is_file() || meta.len() != source.size {
        return Err(format!("{shown} changed while it was being read"));
    }
    let mut out = File::create(dest).map_err(|e| format!("can't create a scan file ({e})"))?;
    let copied = io::copy(&mut (&mut input).take(source.size), &mut out)
        .map_err(|e| format!("{shown} can't be read ({e})"))?;
    let mut probe = [0u8; 1];
    let more = input.read(&mut probe).map_err(|e| format!("{shown} can't be read ({e})"))?;
    if copied != source.size || more != 0 {
        return Err(format!("{shown} changed while it was being read"));
    }
    Ok(())
}

/// One git plumbing call on `repo`, its stdout read as bytes. Isolated: no system or global config, no hooks,
/// no fsmonitor, no replacement objects, and no index or worktree is touched.
fn git_bytes(ctx: &Context, repo: &Path, args: &[&str], name: &str) -> Result<Vec<u8>, String> {
    git_bytes_with(ctx, repo, args, None, name)
}

fn git_bytes_with(
    ctx: &Context,
    repo: &Path,
    args: &[&str],
    input: Option<&[u8]>,
    name: &str,
) -> Result<Vec<u8>, String> {
    let out = ctx.scratch.join(format!("git-{name}.out"));
    let result = git_to_file(ctx, repo, args, input, &out)
        .and_then(|()| fs::read(&out).map_err(|e| format!("can't read git's output ({e})")));
    let _ = fs::remove_file(&out);
    result
}

/// Runs git plumbing `args` on `repo` with stdout written to `out`; a non-zero exit is an error.
fn git_to_file(ctx: &Context, repo: &Path, args: &[&str], input: Option<&[u8]>, out: &Path) -> Result<(), String> {
    let mut full: Vec<String> = [
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
    ]
    .iter()
    .map(|arg| arg.to_string())
    .collect();
    full.push(repo.display().to_string());
    full.extend(args.iter().map(|arg| arg.to_string()));
    let env = GIT_ENV
        .iter()
        .map(|(key, value)| (key.to_string(), value.to_string()))
        .collect();
    let output = invoke_to_file(
        ctx,
        "git",
        full,
        env,
        input,
        Some(ctx.scratch.to_path_buf()),
        Some(out.to_path_buf()),
    )?;
    if output.exit_code != 0 {
        let first = output.stderr.lines().next().unwrap_or("").chars().take(300).collect::<String>();
        return Err(format!("git {} exited {}: {first}", args[0], output.exit_code));
    }
    Ok(())
}

/// One input file a tool reads by its own name: `file` is its copy (`<dir>/<number>/<name>`, the name is the original
/// file name, so the tool's own rules on names apply), and `origins` are the paths (and commits) it stands for.
pub struct Item {
    pub number: usize,
    pub file: PathBuf,
    pub origins: Vec<Origin>,
}

/// The staged input of one gate call: the named copies, removed when the value is dropped.
pub struct Staged {
    root: PathBuf,
    dir: PathBuf,
    items: Vec<Item>,
}

impl Staged {
    /// The directory holding the copies (`<number>/<name>` each): the directory a tool is given.
    pub fn dir(&self) -> &Path {
        &self.dir
    }

    pub fn items(&self) -> &[Item] {
        &self.items
    }

    /// The item a tool reported under `reported` (a path inside the copies): its number is the directory name.
    pub fn item_of(&self, reported: &str) -> Option<&Item> {
        let number: usize = Path::new(reported).parent()?.file_name()?.to_str()?.parse().ok()?;
        self.items.iter().find(|item| item.number == number)
    }
}

impl Drop for Staged {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}

/// The last component of an origin path (its file name), if it has one.
pub fn file_name_of(path: &str) -> Option<String> {
    Path::new(path).file_name().and_then(|name| name.to_str()).map(str::to_string)
}

/// Materialises `input` and copies every file of it (the file-name listings excluded) into `<root>/files/<n>/<name>`,
/// for a tool that reads files by name. With `names`, only the files whose original name is one of them. The copies
/// are removed when the returned value is dropped; the caps and every safety rule of `materialise` apply.
pub fn stage(ctx: &Context, gate: &str, input: &Input, names: Option<&[String]>) -> Result<Staged, Vec<String>> {
    let root = ctx.scratch.join(format!("{gate}-input"));
    let _ = fs::remove_dir_all(&root);
    let flat = root.join("flat");
    let dir = root.join("files");
    let io_problem = |what: &str, e: io::Error| vec![format!("{what} ({e})")];
    fs::create_dir_all(&flat).map_err(|e| io_problem(&format!("can't create {}", flat.display()), e))?;
    fs::create_dir_all(&dir).map_err(|e| io_problem(&format!("can't create {}", dir.display()), e))?;
    let mut staged = Staged {
        root: root.clone(),
        dir: dir.clone(),
        items: Vec::new(),
    };
    let mat = materialise(ctx, input, &flat, false).map_err(|e| vec![e])?;
    if !mat.problems.is_empty() {
        return Err(mat.problems);
    }
    let files = mat.origins.len() - mat.listings;
    let mut items = Vec::new();
    for (number, origins) in mat.origins.iter().take(files).enumerate() {
        let wanted = |name: &String| names.is_none_or(|list| list.iter().any(|n| n == name));
        let Some(name) = origins.iter().filter_map(|o| file_name_of(&o.path)).find(wanted) else {
            continue;
        };
        let copy_dir = dir.join(number.to_string());
        fs::create_dir_all(&copy_dir).map_err(|e| io_problem(&format!("can't create {}", copy_dir.display()), e))?;
        let file = copy_dir.join(&name);
        fs::copy(flat.join(number.to_string()), &file).map_err(|e| io_problem(&format!("can't copy {}", name), e))?;
        items.push(Item {
            number,
            file,
            origins: origins.clone(),
        });
    }
    let _ = fs::remove_dir_all(&flat);
    staged.items = items;
    Ok(staged)
}

/// A finding a tool reported under a path of the staged copies, mapped to the paths it stands for: one finding per
/// origin (the path, and the commit in the message when the origin has one). A path that is no staged copy is a problem
/// (the gate errors), never a finding under a number.
pub fn to_origins(staged: &Staged, finding: Finding, problems: &mut Vec<String>) -> Vec<Finding> {
    // A raw finding (an entry whose fields can't be read) names no file: it stays as it is, the raw entry as its message.
    if finding.path.is_empty() {
        return vec![finding];
    }
    let Some(item) = staged.item_of(&finding.path) else {
        problems.push(format!(
            "{} reported {} in a file the gate did not stage: the report can't be mapped back to a path",
            finding.tool, finding.rule
        ));
        return vec![];
    };
    item.origins
        .iter()
        .map(|origin| Finding {
            tool: finding.tool.clone(),
            rule: finding.rule.clone(),
            path: origin.path.clone(),
            line: finding.line,
            message: match &origin.commit {
                Some(commit) => format!("{} (commit {commit})", finding.message),
                None => finding.message.clone(),
            },
        })
        .collect()
}

/// The report of a gate whose staging failed: an error naming each problem.
pub fn staging_failed(gate: &str, problems: Vec<String>) -> Report {
    Report {
        gate: gate.to_string(),
        status: Status::Error,
        findings: vec![],
        problems,
        notes: vec![],
    }
}

/// The report of a gate with no input at all: a pass (the scanner has nothing to read).
pub fn no_input(gate: &str) -> Report {
    Report {
        gate: gate.to_string(),
        status: Status::Pass,
        findings: vec![],
        problems: vec![],
        notes: vec![],
    }
}

/// The range check of a range input (`<a>..<b>`, or a single rev), as the gitleaks range gate applies it.
pub fn check_range(range: &str) -> Result<(), String> {
    if range.contains("..") {
        return validate::range(range);
    }
    validate::range(&format!("{range}..{range}"))
        .map_err(|_| format!("range {range:?} is neither <rev>..<rev> nor a plain <rev>"))
}
