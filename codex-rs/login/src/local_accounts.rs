//! Process-local credential selection. Configuration and session storage keep their Codex home.

use std::io;
use std::path::Path;
use std::path::PathBuf;
use std::sync::OnceLock;

static SELECTED: OnceLock<(PathBuf, PathBuf)> = OnceLock::new();

pub fn profile_directory(home: &Path, alias: &str) -> io::Result<PathBuf> {
    if alias.is_empty()
        || alias.len() > 48
        || !alias
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Use lowercase letters, digits or hyphens for the account alias.",
        ));
    }
    let mut directory = home.to_path_buf();
    for component in ["account-routing", "profiles", alias] {
        directory.push(component);
        check_path(&directory, /*directory*/ true)?;
    }
    for name in ["auth.json", "auth.lock"] {
        check_path(&directory.join(name), /*directory*/ false)?;
    }
    Ok(directory)
}

fn check_path(path: &Path, directory: bool) -> io::Result<()> {
    match path.symlink_metadata() {
        Ok(metadata) if (directory && metadata.is_dir()) || (!directory && metadata.is_file()) => {
            Ok(())
        }
        Ok(_) => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Named account storage must use regular files and directories.",
        )),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error),
    }
}

pub fn select(home: PathBuf, alias: &str, create: bool) -> io::Result<()> {
    let directory = profile_directory(&home, alias)?;
    if create {
        let mut builder = std::fs::DirBuilder::new();
        builder.recursive(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&directory)?;
    }
    if !directory.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotFound,
            format!("No stored profile for '{alias}'. Run codex --account {alias} login."),
        ));
    }
    SELECTED
        .set((home, directory))
        .map_err(|_| io::Error::other("An account is already selected for this process."))
}

pub fn is_selected() -> bool {
    SELECTED.get().is_some()
}

pub(crate) fn storage_directory(home: &Path) -> &Path {
    match SELECTED.get() {
        Some((shared, directory)) if shared == home => directory,
        _ => home,
    }
}
