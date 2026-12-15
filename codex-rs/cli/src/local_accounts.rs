use std::ffi::OsString;
use std::io;
use std::path::Path;
use std::path::PathBuf;

use anyhow::Context;
use anyhow::Result;
use anyhow::ensure;
use codex_config::config_toml::AccountRoutingToml;
use codex_login::local_accounts::profile_directory;
use serde::Deserialize;

#[derive(Default, Deserialize)]
struct UserConfig {
    #[serde(default)]
    account_routing: AccountRoutingToml,
}

/// Support the old account commands without changing the upstream subcommands.
pub(super) fn normalize_args(mut args: Vec<OsString>) -> Result<Vec<OsString>> {
    match args.get(1).and_then(|value| value.to_str()) {
        Some("accounts") => match args.get(2).and_then(|value| value.to_str()) {
            Some("list") if args.len() == 3 => {
                args.truncate(2);
                args[1] = "--list-accounts".into();
            }
            Some("login" | "logout")
                if args
                    .get(3)
                    .is_some_and(|value| !value.to_string_lossy().starts_with('-')) =>
            {
                args[1] = "--account".into();
                args.swap(2, 3);
            }
            Some("--help" | "-h") => {
                args.remove(1);
            }
            _ => anyhow::bail!(
                "Use codex accounts list, codex accounts login ALIAS, or codex accounts logout ALIAS."
            ),
        },
        Some("account") => {
            args[1] = "--account".into();
        }
        _ => {}
    }
    Ok(args)
}

fn read_config(home: &Path) -> Result<AccountRoutingToml> {
    match std::fs::read_to_string(home.join("config.toml")) {
        Ok(text) => Ok(toml::from_str::<UserConfig>(&text)
            .context("Reading named accounts in the user config")?
            .account_routing),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(AccountRoutingToml::default()),
        Err(error) => Err(error.into()),
    }
}

fn project_accounts<'a>(
    cwd: Option<&Path>,
    config: &'a AccountRoutingToml,
) -> Result<&'a [String]> {
    let current = std::env::current_dir()?;
    let project = match cwd {
        Some(cwd) => current.join(cwd).canonicalize()?,
        None => current.canonicalize()?,
    };
    let mut most_specific: Option<(usize, &[String])> = None;
    for (folder, accounts) in &config.folders {
        let folder = if let Ok(relative) = folder.strip_prefix("~/") {
            let home = std::env::var_os("HOME").context("HOME is required for ~/ account rules")?;
            PathBuf::from(home).join(relative)
        } else {
            ensure!(
                folder.is_absolute(),
                "Account folder rules must use absolute or ~/ paths."
            );
            folder.clone()
        };
        let folder = match folder.canonicalize() {
            Ok(path) => path,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
        };
        let depth = folder.components().count();
        if project.starts_with(&folder) {
            if let Some((previous, other)) = most_specific
                && depth == previous
            {
                ensure!(
                    other == accounts,
                    "Conflicting account rules for the same folder."
                );
            }
            if most_specific.is_none_or(|(previous, _)| depth > previous) {
                most_specific = Some((depth, accounts));
            }
        }
    }
    Ok(most_specific.map_or(config.accounts.as_slice(), |(_, accounts)| accounts))
}

pub(super) fn list(home: &Path, cwd: Option<&Path>) -> Result<()> {
    let config = read_config(home)?;
    let accounts = project_accounts(cwd, &config)?;
    if accounts.is_empty() {
        println!("No named accounts are enabled for this directory.");
    }
    for account in accounts {
        let profile = profile_directory(home, account)?;
        println!(
            "{account}\t{}",
            if profile.is_dir() {
                "profile present"
            } else {
                "login required"
            }
        );
    }
    Ok(())
}

pub(super) fn select(
    home: PathBuf,
    alias: &str,
    cwd: Option<&Path>,
    login: bool,
    session: bool,
) -> Result<()> {
    if session {
        let config = read_config(&home)?;
        ensure!(
            project_accounts(cwd, &config)?
                .iter()
                .any(|candidate| candidate == alias),
            "Account '{alias}' is not enabled for this directory.",
        );
    }
    ensure!(
        !codex_login::is_workload_identity_selected(),
        "Named accounts are unavailable with workload identity.",
    );
    for variable in [
        codex_login::OPENAI_API_KEY_ENV_VAR,
        codex_login::CODEX_API_KEY_ENV_VAR,
        codex_login::CODEX_ACCESS_TOKEN_ENV_VAR,
    ] {
        ensure!(
            std::env::var_os(variable).is_none_or(|value| value.is_empty()),
            "Unset {variable} before selecting a named ChatGPT account.",
        );
    }
    codex_login::local_accounts::select(home, alias, login)?;
    if session {
        eprintln!("Codex account: {alias}");
    }
    Ok(())
}
