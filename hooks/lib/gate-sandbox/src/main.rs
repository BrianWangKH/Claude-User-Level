//! Applies the installed Gate profile inside the existing bwrap namespace.
#![forbid(unsafe_code)]

use gate_sandbox::{Access, PathGrant, StrictGateProfile};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};

fn launch() -> Result<(), String> {
    // nosemgrep: args-os — this binary parses argv as CLI parameters, not as a security decision.
    let (mut grants, read_mounts, command) = parse_args(std::env::args_os().skip(1))?;
    add_read_mounts(&mut grants, read_mounts)?;
    let profile = StrictGateProfile::compile(grants).map_err(|error| format!("{error:?}"))?;
    let mut command = command.into_iter();
    let target = command.next().ok_or("missing target program")?;
    profile
        .exec(Command::new(target).args(command))
        .map(|never| match never {})
        .map_err(|error| format!("{error:?}"))
}

fn parse_args(
    args: impl IntoIterator<Item = std::ffi::OsString>,
) -> Result<(Vec<PathGrant>, Vec<PathBuf>, Vec<std::ffi::OsString>), String> {
    let mut args = args.into_iter();
    let mut grants = Vec::new();
    let mut read_mounts = Vec::new();
    while let Some(option) = args.next() {
        if option == "--" {
            let target = args.next().ok_or("missing target program")?;
            return Ok((grants, read_mounts, std::iter::once(target).chain(args).collect()));
        }
        if option == "--list-root" {
            grants.push(PathGrant::list_root());
            continue;
        }
        let path = args.next().ok_or("missing grant path")?;
        let canonical = Path::new(&path)
            .canonicalize()
            .map_err(|error| format!("cannot resolve grant {path:?}: {error}"))?;
        let grant = match option.to_str() {
            Some("--ro") => PathGrant::read_only(canonical),
            Some("--rw") => PathGrant::read_write(canonical),
            Some("--mounted-ro") => {
                read_mounts.push(canonical);
                continue;
            }
            _ => return Err(format!("unknown grant flag {option:?}")),
        };
        add_grant(&mut grants, grant);
    }
    Err("missing -- before target command".into())
}

fn add_read_mounts(grants: &mut Vec<PathGrant>, read_mounts: Vec<PathBuf>) -> Result<(), String> {
    let mountinfo = std::fs::read("/proc/self/mountinfo").map_err(|error| error.to_string())?;
    for path in read_mounts {
        if grants
            .iter()
            .any(|grant| grant.access() == Access::ReadWrite && path.starts_with(grant.path()))
        {
            // Landlock permissions on an ancestor cannot subtract child rights.
            // Retain the child boundary only when bwrap really mounted it RO.
            if !is_read_only_mount(&mountinfo, &path) {
                return Err(format!("expected read-only mount at {path:?}"));
            }
        } else {
            add_grant(grants, PathGrant::read_only(path));
        }
    }
    Ok(())
}

fn is_read_only_mount(mountinfo: &[u8], path: &Path) -> bool {
    let mut encoded = Vec::new();
    for &byte in path.as_os_str().as_encoded_bytes() {
        match byte {
            b' ' => encoded.extend(b"\\040"),
            b'\t' => encoded.extend(b"\\011"),
            b'\n' => encoded.extend(b"\\012"),
            b'\\' => encoded.extend(b"\\134"),
            _ => encoded.push(byte),
        }
    }
    let mut found = false;
    for line in mountinfo.split(|byte| *byte == b'\n') {
        let mut fields = line.split(|byte| *byte == b' ');
        if fields.nth(4) != Some(encoded.as_slice()) {
            continue;
        }
        let read_only = fields
            .next()
            .is_some_and(|flags| flags.split(|byte| *byte == b',').any(|flag| flag == b"ro"));
        if !read_only {
            return false;
        }
        found = true;
    }
    found
}

fn add_grant(grants: &mut Vec<PathGrant>, grant: PathGrant) {
    // Canonical aliases of the same access can share a covering path. Keep
    // mixed permissions for the policy compiler to reject explicitly.
    let covers = |outer: &PathGrant, inner: &PathGrant| {
        outer.access() == inner.access() && inner.path().starts_with(outer.path())
    };
    if !grants.iter().any(|existing| covers(existing, &grant)) {
        grants.retain(|existing| !covers(&grant, existing));
        grants.push(grant);
    }
}

fn main() -> ExitCode {
    match launch() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("gate-sandbox: target not started: {error}");
            ExitCode::from(126)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn list_root_option_is_fixed_to_list_only_root_and_takes_no_path() {
        let args = ["--list-root", "--", "/usr/bin/cat", "/etc/hosts"]
            .into_iter()
            .map(std::ffi::OsString::from);
        let (grants, read_mounts, command) = parse_args(args).unwrap();
        assert_eq!(grants, vec![PathGrant::list_root()]);
        assert!(read_mounts.is_empty());
        assert_eq!(command[0], "/usr/bin/cat");

        let stray_path = ["--list-root", "/tmp", "--", "/usr/bin/true"]
            .into_iter()
            .map(std::ffi::OsString::from);
        assert!(parse_args(stray_path).is_err());

        assert!(StrictGateProfile::compile(vec![PathGrant::read_only("/")]).is_err());
        assert!(StrictGateProfile::compile(vec![PathGrant::list_root(), PathGrant::read_only("/usr")]).is_ok());
    }

    #[test]
    fn redundant_grants_collapse_in_either_order() {
        let parent = PathGrant::read_only("/usr");
        let alias = PathGrant::read_only("/usr/lib");
        for inputs in [[parent.clone(), alias.clone()], [alias, parent.clone()]] {
            let mut grants = Vec::new();
            for grant in inputs {
                add_grant(&mut grants, grant);
            }
            assert_eq!(grants, std::slice::from_ref(&parent));
        }
    }

    #[test]
    fn writable_parent_never_discards_a_read_only_child() {
        let mut grants = vec![PathGrant::read_write("/tmp")];
        add_grant(&mut grants, PathGrant::read_only("/tmp/worktree"));
        assert!(StrictGateProfile::compile(grants).is_err());
    }

    #[test]
    fn mount_verification_requires_an_exact_read_only_mount() {
        let path = Path::new("/tmp/read only");
        let ro = b"37 20 8:1 / /tmp/read\\040only ro,nosuid - ext4 /dev/root rw\n";
        let rw = b"37 20 8:1 / /tmp/read\\040only rw,nosuid - ext4 /dev/root rw\n";
        assert!(is_read_only_mount(ro, path));
        assert!(!is_read_only_mount(rw, path));
        assert!(!is_read_only_mount(ro, &path.join("child")));
    }
}
