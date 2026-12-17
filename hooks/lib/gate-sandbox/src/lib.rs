//! Strict Landlock filesystem policy applied inside the Gate sandbox.
#![forbid(unsafe_code)]

use std::io;
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::Command;

use landlock::{
    Access as _, AccessFs, BitFlags, CompatLevel, Compatible as _, PathBeneath, PathFd,
    RestrictionStatus, Ruleset, RulesetAttr, RulesetCreatedAttr, RulesetStatus, ABI,
};

const PROFILE_ABI: ABI = ABI::V3;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Access {
    ReadOnly,
    ReadWrite,
    ListOnly,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct PathGrant {
    path: PathBuf,
    access: Access,
}

impl PathGrant {
    pub fn read_only(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            access: Access::ReadOnly,
        }
    }

    pub fn read_write(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            access: Access::ReadWrite,
        }
    }

    /// Permit listing `/` without opening its files or executing programs there.
    pub fn list_root() -> Self {
        Self {
            path: PathBuf::from("/"),
            access: Access::ListOnly,
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn access(&self) -> Access {
        self.access
    }
}

/// A compiled strict gate-fixture profile. Every unlisted filesystem path is denied.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct StrictGateProfile {
    grants: Vec<PathGrant>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum PolicyError {
    NoGrants,
    FilesystemRoot,
    ListOnlyRequiresFilesystemRoot(PathBuf),
    NotAbsolute(PathBuf),
    NonCanonical(PathBuf),
    OverlappingPaths(PathBuf, PathBuf),
}

impl StrictGateProfile {
    /// Compile explicit, canonical paths into a deterministic profile.
    ///
    /// Paths must already be canonicalized by the I/O boundary. This pure step
    /// rejects parent traversal, non-absolute paths, duplicate paths, and ancestor
    /// overlaps, since Landlock permissions from overlapping rules are cumulative.
    pub fn compile(mut grants: Vec<PathGrant>) -> Result<Self, PolicyError> {
        if grants.is_empty() {
            return Err(PolicyError::NoGrants);
        }
        for grant in &grants {
            validate_path(&grant.path, grant.access)?;
        }
        grants.sort_by(|left, right| left.path.cmp(&right.path));
        for (index, first) in grants.iter().enumerate() {
            for second in grants.iter().skip(index + 1) {
                if first.path == Path::new("/")
                    && first.access == Access::ListOnly
                    && second.path != Path::new("/")
                {
                    continue;
                }
                if second.path.starts_with(&first.path) {
                    return Err(PolicyError::OverlappingPaths(
                        first.path.clone(),
                        second.path.clone(),
                    ));
                }
            }
        }
        Ok(Self { grants })
    }

    pub fn grants(&self) -> &[PathGrant] {
        &self.grants
    }

    /// Apply the profile to the current thread and require complete enforcement.
    ///
    /// Any unsupported requested access, ruleset error, or partial status is an
    /// error. A caller must not start the target process unless this returns `Ok`.
    pub fn enforce_current_thread(&self) -> Result<RestrictionStatus, EnforceError> {
        for grant in &self.grants {
            match grant.path.canonicalize() {
                Ok(canonical) if canonical == grant.path => {}
                _ => return Err(EnforceError::InvalidPath(grant.path.clone())),
            }
        }
        let mut ruleset = Ruleset::default()
            .set_compatibility(CompatLevel::HardRequirement)
            .handle_access(AccessFs::from_all(PROFILE_ABI))?
            .create()?;
        for grant in &self.grants {
            let directory = grant.path.is_dir();
            let rights = access_rights(grant.access, directory);
            let parent = PathFd::new(&grant.path)
                .map_err(|error| EnforceError::OpenPath(grant.path.clone(), error))?;
            ruleset = ruleset.add_rule(PathBeneath::new(parent, rights))?;
        }
        let status = ruleset.no_new_privs(true).restrict_self()?;
        if status.ruleset != RulesetStatus::FullyEnforced || !status.no_new_privs {
            return Err(EnforceError::NotFullyEnforced(status));
        }
        Ok(status)
    }

    /// Replace a dedicated, trusted launcher with its target only after full enforcement.
    pub fn exec(&self, command: &mut Command) -> Result<std::convert::Infallible, EnforceError> {
        self.enforce_current_thread()?;
        Err(EnforceError::Exec(command.exec()))
    }
}

fn access_rights(access: Access, directory: bool) -> BitFlags<AccessFs> {
    let rights = match access {
        Access::ReadOnly => AccessFs::from_read(PROFILE_ABI),
        Access::ReadWrite => AccessFs::from_all(PROFILE_ABI),
        Access::ListOnly => AccessFs::ReadDir.into(),
    };
    if directory {
        rights
    } else {
        rights & AccessFs::from_file(PROFILE_ABI)
    }
}

fn validate_path(path: &Path, access: Access) -> Result<(), PolicyError> {
    if !path.is_absolute() {
        return Err(PolicyError::NotAbsolute(path.to_path_buf()));
    }
    if path == Path::new("/") {
        return if access == Access::ListOnly {
            Ok(())
        } else {
            Err(PolicyError::FilesystemRoot)
        };
    }
    if access == Access::ListOnly {
        return Err(PolicyError::ListOnlyRequiresFilesystemRoot(path.to_path_buf()));
    }
    if path
        .components()
        .any(|part| matches!(part, Component::ParentDir))
        || path.components().collect::<PathBuf>() != path
    {
        return Err(PolicyError::NonCanonical(path.to_path_buf()));
    }
    Ok(())
}

#[derive(Debug)]
pub enum EnforceError {
    Ruleset(landlock::RulesetError),
    InvalidPath(PathBuf),
    OpenPath(PathBuf, landlock::PathFdError),
    NotFullyEnforced(RestrictionStatus),
    Exec(io::Error),
}

impl From<landlock::RulesetError> for EnforceError {
    fn from(error: landlock::RulesetError) -> Self {
        Self::Ruleset(error)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn profile_sorts_grants_stably() {
        let profile = StrictGateProfile::compile(vec![
            PathGrant::read_write("/tmp/fixture/out"),
            PathGrant::read_only("/tmp/fixture/input"),
        ])
        .unwrap();
        assert_eq!(profile.grants()[0].path(), Path::new("/tmp/fixture/input"));
        assert_eq!(profile.grants()[1].path(), Path::new("/tmp/fixture/out"));
    }

    #[test]
    fn profile_rejects_empty_and_relative_path_sets() {
        assert_eq!(
            StrictGateProfile::compile(vec![]),
            Err(PolicyError::NoGrants)
        );
        assert_eq!(
            StrictGateProfile::compile(vec![PathGrant::read_only("relative")]),
            Err(PolicyError::NotAbsolute(PathBuf::from("relative"))),
        );
    }

    #[test]
    fn profile_rejects_parent_traversal_and_overlaps() {
        assert_eq!(
            StrictGateProfile::compile(vec![PathGrant::read_only("/tmp/../etc")]),
            Err(PolicyError::NonCanonical(PathBuf::from("/tmp/../etc"))),
        );
        assert_eq!(
            StrictGateProfile::compile(vec![
                PathGrant::read_only("/tmp/fixture"),
                PathGrant::read_write("/tmp/fixture/output"),
            ]),
            Err(PolicyError::OverlappingPaths(
                PathBuf::from("/tmp/fixture"),
                PathBuf::from("/tmp/fixture/output"),
            )),
        );
    }

    #[test]
    fn list_only_access_is_exactly_directory_listing_and_only_applies_to_root() {
        let list = access_rights(Access::ListOnly, true);
        let read_dir: BitFlags<AccessFs> = AccessFs::ReadDir.into();
        assert_eq!(list, read_dir);
        assert!(access_rights(Access::ListOnly, false).is_empty());

        let root = PathGrant::list_root();
        assert_eq!(root.path(), Path::new("/"));
        assert_eq!(root.access(), Access::ListOnly);
        assert!(StrictGateProfile::compile(vec![root.clone(), PathGrant::read_only("/usr")]).is_ok());
        assert_eq!(
            StrictGateProfile::compile(vec![root.clone(), root]),
            Err(PolicyError::OverlappingPaths(PathBuf::from("/"), PathBuf::from("/"))),
        );
        assert_eq!(
            StrictGateProfile::compile(vec![PathGrant { path: PathBuf::from("/tmp"), access: Access::ListOnly }]),
            Err(PolicyError::ListOnlyRequiresFilesystemRoot(PathBuf::from("/tmp"))),
        );
        assert_eq!(
            StrictGateProfile::compile(vec![PathGrant::read_only("/")]),
            Err(PolicyError::FilesystemRoot),
        );
    }

    #[test]
    fn file_access_omits_directory_rights_and_keeps_file_rights() {
        let read = access_rights(Access::ReadOnly, false);
        assert!(read.contains(AccessFs::Execute));
        assert!(read.contains(AccessFs::ReadFile));
        assert!(!read.contains(AccessFs::ReadDir));
        assert!(!read.contains(AccessFs::WriteFile));

        let write = access_rights(Access::ReadWrite, false);
        assert!(write.contains(AccessFs::ReadFile));
        assert!(write.contains(AccessFs::WriteFile));
        assert!(!write.contains(AccessFs::ReadDir));
    }
}
