//! Process-local credential selection for the CLI. The Codex home stays shared.

use std::fs::File;
use std::fs::OpenOptions;
use std::io;
use std::io::Write;
use std::path::Path;
use std::path::PathBuf;
use std::sync::OnceLock;

use codex_protocol::ThreadId;
use serde::Deserialize;
use serde::Serialize;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct AccountIdentity {
    pub user: String,
    pub workspace: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub struct ThreadAccount {
    pub alias: String,
    pub identity: AccountIdentity,
}

struct Routing {
    home: PathBuf,
    storage: PathBuf,
    binding: Option<ThreadAccount>,
    allow_failover: bool,
}

static ROUTING: OnceLock<Routing> = OnceLock::new();

pub fn profile_home(home: &Path, alias: &str) -> io::Result<PathBuf> {
    if alias.is_empty()
        || alias.len() > 48
        || !alias
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Invalid account alias (use lowercase letters, digits or hyphens).",
        ));
    }
    let mut path = home.to_path_buf();
    for component in ["account-routing", "profiles", alias, "auth.json"] {
        path.push(component);
        match std::fs::symlink_metadata(&path) {
            Ok(metadata) if metadata.is_symlink() => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    "Routed account storage cannot use symbolic links.",
                ));
            }
            Ok(_) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    path.pop();
    Ok(path)
}

pub fn activate(
    home: PathBuf,
    alias: &str,
    binding: Option<ThreadAccount>,
    allow_failover: bool,
) -> io::Result<()> {
    let storage = profile_home(&home, alias)?;
    ROUTING
        .set(Routing {
            home,
            storage,
            binding,
            allow_failover,
        })
        .map_err(|_| io::Error::other("A Codex account is already selected for this process."))
}

/// Returns the local alias shown by an interactive routed session.
pub fn active_account_alias() -> Option<&'static str> {
    Some(active_account()?.alias.as_str())
}

pub fn active_account() -> Option<&'static ThreadAccount> {
    ROUTING.get()?.binding.as_ref()
}

pub fn allows_failover() -> bool {
    ROUTING.get().is_some_and(|route| route.allow_failover)
}

pub(crate) fn auth_home(home: &Path) -> PathBuf {
    ROUTING
        .get()
        .filter(|route| route.home == home)
        .map_or_else(|| home.to_path_buf(), |route| route.storage.clone())
}

pub fn is_active() -> bool {
    ROUTING.get().is_some()
}

pub(crate) fn is_routed_storage(profile: &Path) -> bool {
    ROUTING.get().is_some_and(|route| route.storage == profile)
}

/// Hold this across the OAuth exchange and token commit. The launcher also
/// takes this lock before shutting down a quota helper.
pub async fn lock_refresh(profile: PathBuf) -> io::Result<File> {
    tokio::task::spawn_blocking(move || {
        let lock = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(profile.join("refresh.lock"))?;
        lock.lock()?;
        Ok(lock)
    })
    .await
    .map_err(io::Error::other)?
}

pub fn thread_account(home: &Path, thread: ThreadId) -> io::Result<Option<ThreadAccount>> {
    match std::fs::read(binding_path(home, thread)) {
        Ok(bytes) => serde_json::from_slice(&bytes)
            .map(Some)
            .map_err(io::Error::other),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error),
    }
}

pub fn record_thread_account(thread: ThreadId) -> io::Result<()> {
    let Some(route) = ROUTING.get() else {
        return Ok(());
    };
    let Some(binding) = &route.binding else {
        return Ok(());
    };
    let path = binding_path(&route.home, thread);
    let directory = route.home.join("account-routing").join("bindings");
    std::fs::create_dir_all(&directory)?;
    let mut file = tempfile::NamedTempFile::new_in(directory)?;
    serde_json::to_writer(file.as_file_mut(), binding)?;
    file.flush()?;
    file.persist(path).map_err(|error| error.error)?;
    Ok(())
}

fn binding_path(home: &Path, thread: ThreadId) -> PathBuf {
    home.join("account-routing")
        .join("bindings")
        .join(format!("{thread}.json"))
}
