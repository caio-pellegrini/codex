//! Choose credentials before starting a local Codex session.

use std::collections::HashSet;
use std::fs::File;
use std::fs::OpenOptions;
use std::fs::{self};
use std::io::Write;
use std::io::{self};
use std::path::Path;
use std::path::PathBuf;
use std::process::Stdio;
use std::time::Duration;

use anyhow::Context;
use anyhow::Result;
use anyhow::bail;
use anyhow::ensure;
use codex_app_server_protocol::GetAccountRateLimitsResponse;
use codex_app_server_protocol::Model;
use codex_app_server_protocol::ModelListResponse;
use codex_config::config_toml::AccountRoutingToml;
use codex_exec::Command as ExecCommand;
use codex_login::AuthCredentialsStoreMode;
use codex_login::AuthKeyringBackendKind;
use codex_login::account_routing::AccountIdentity;
use codex_login::account_routing::ThreadAccount;
use codex_login::account_routing::activate;
use codex_login::account_routing::active_account;
use codex_login::account_routing::lock_refresh;
use codex_login::account_routing::profile_home;
use codex_login::account_routing::thread_account;
use codex_login::load_auth_dot_json;
use codex_protocol::ThreadId;
use codex_tui::AccountRoutingFailure;
use codex_tui::Cli as TuiCli;
use serde::Deserialize;
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::Value;
use serde_json::json;
use tempfile::NamedTempFile;
use tokio::io::AsyncBufReadExt;
use tokio::io::AsyncWriteExt;
use tokio::io::BufReader;
use tokio::process::Child;
use tokio::process::ChildStdin;
use tokio::process::ChildStdout;
use tokio::process::Command;

const PROFILE_ENV: &str = "CODEX_INTERNAL_ROUTED_ACCOUNT";
pub(crate) const PICKER_RESULT_ENV: &str = "CODEX_INTERNAL_RESUME_PICKER_RESULT";
pub(crate) const FAILOVER_OPTION: &str = "--internal-account-failover";
const CONTINUE_PROMPT: &str = "Continue the interrupted task from the saved conversation. Review the work and tool results already recorded before taking further action.";
const REQUEST_TIMEOUT: Duration = Duration::from_secs(8);

#[derive(Debug, clap::Parser)]
pub(crate) struct AccountsCommand {
    #[command(subcommand)]
    action: Action,
}

#[derive(Debug, clap::Subcommand)]
enum Action {
    /// Sign in to a named ChatGPT account using the browser.
    Login {
        alias: String,
        #[arg(long)]
        device_auth: bool,
    },
    /// Check current usage and authentication status for all saved accounts.
    List,
    /// Sign out of a named account.
    Logout { alias: String },
}

pub(crate) fn initialize_helper() -> Result<()> {
    if let Ok(alias) = std::env::var(PROFILE_ENV) {
        activate(super::find_codex_home()?.to_path_buf(), &alias, None, false)?;
    }
    Ok(())
}

pub(crate) async fn accounts(command: AccountsCommand) -> Result<()> {
    let home = super::find_codex_home()?;
    let (alias, args, is_login) = match command.action {
        Action::Login { alias, device_auth } => {
            let profile = profile_home(&home, &alias)?;
            private_dir(&profile)?;
            let args = if device_auth {
                vec!["login", "--device-auth"]
            } else {
                vec!["login"]
            };
            (alias, args, true)
        }
        Action::Logout { alias } => {
            if !profile_home(&home, &alias)?.is_dir() {
                bail!("Unknown Codex account {alias}.");
            }
            (alias, vec!["logout"], false)
        }
        Action::List => {
            let profiles = home.join("account-routing/profiles");
            let entries = match fs::read_dir(profiles) {
                Ok(entries) => entries,
                Err(error) if error.kind() == io::ErrorKind::NotFound => {
                    println!("No named Codex accounts. Use `codex accounts login <name>`.");
                    return Ok(());
                }
                Err(error) => return Err(error.into()),
            };
            let mut aliases = entries
                .filter_map(|entry| {
                    let entry = entry.ok()?;
                    entry.file_type().ok()?.is_dir().then_some(())?;
                    entry.file_name().into_string().ok()
                })
                .collect::<Vec<_>>();
            aliases.sort();
            if aliases.is_empty() {
                println!("No named Codex accounts. Use `codex accounts login <name>`.");
                return Ok(());
            }
            let cwd = std::env::current_dir()?;
            let accounts = futures::future::join_all(
                aliases.into_iter().map(|alias| probe(&home, &cwd, alias)),
            )
            .await;
            let width = accounts
                .iter()
                .map(|account| account.alias.len())
                .max()
                .unwrap_or(0);
            for account in accounts {
                println!(
                    "{:<width$}  {}",
                    account.alias,
                    status_label(&account.status)
                );
            }
            return Ok(());
        }
    };
    let login_lock = account_lock(&home, &alias)?;
    login_lock.try_lock().map_err(|error| {
        anyhow::anyhow!("Cannot change the login for {alias} while it is in use: {error}")
    })?;
    let status = executable(&home, Some(&alias))?.args(args).status().await?;
    ensure!(
        status.success(),
        "Codex account command failed for {alias}."
    );
    if is_login {
        ensure!(
            identity(&home, &alias).is_some(),
            "This account needs a ChatGPT login and `cli_auth_credentials_store = \"file\"`."
        );
    }
    Ok(())
}

#[derive(Default)]
struct RoutingConfig {
    accounts: Vec<String>,
    folders: Vec<(PathBuf, Vec<String>)>,
}

impl RoutingConfig {
    fn load(home: &Path) -> Result<Option<Self>> {
        let path = home.join("config.toml");
        let contents = match fs::read_to_string(&path) {
            Ok(contents) => contents,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error.into()),
        };
        #[derive(Deserialize)]
        struct UserRouting {
            account_routing: Option<AccountRoutingToml>,
            cli_auth_credentials_store: Option<AuthCredentialsStoreMode>,
        }
        let config: UserRouting = toml::from_str(&contents)?;
        let Some(routing) = config.account_routing else {
            return Ok(None);
        };
        ensure!(
            config.cli_auth_credentials_store.unwrap_or_default() == AuthCredentialsStoreMode::File,
            "Account routing requires `cli_auth_credentials_store = \"file\"`."
        );
        let mut folders = Vec::new();
        for (folder, accounts) in routing.folders {
            let folder = if let Some(suffix) = folder.strip_prefix("~/") {
                std::env::home_dir()
                    .context("Cannot expand ~ without a home directory")?
                    .join(suffix)
            } else {
                PathBuf::from(folder)
            };
            ensure!(
                folder.is_absolute(),
                "Account routing folder must be absolute: {}",
                folder.display()
            );
            let folder = resolved_path(&folder);
            ensure!(
                !folders.iter().any(|(prefix, _)| prefix == &folder),
                "Duplicate account routing folder: {}",
                folder.display()
            );
            folders.push((folder, accounts));
        }
        for alias in routing
            .accounts
            .iter()
            .chain(folders.iter().flat_map(|(_, accounts)| accounts))
        {
            profile_home(home, alias)?;
        }
        Ok(Some(Self {
            accounts: routing.accounts,
            folders,
        }))
    }

    fn accounts_for(&self, cwd: &Path) -> &[String] {
        let cwd = resolved_path(cwd);
        self.folders
            .iter()
            .filter(|(prefix, _)| cwd.starts_with(prefix))
            .max_by_key(|(prefix, _)| prefix.components().count())
            .map_or(self.accounts.as_slice(), |(_, accounts)| accounts)
    }

    fn session_accounts(&self, cwd: &Path, session_cwd: &Path, cd: bool) -> Vec<String> {
        let mut seen = HashSet::new();
        self.accounts_for(session_cwd)
            .iter()
            .filter(|alias| !cd || self.accounts_for(cwd).contains(alias))
            .filter(|alias| seen.insert(alias.as_str()))
            .cloned()
            .collect()
    }
}

fn resolved_path(path: &Path) -> PathBuf {
    path.canonicalize().unwrap_or_else(|_| path.to_path_buf())
}

#[derive(Deserialize)]
struct LocalThread {
    id: String,
    cwd: PathBuf,
    path: Option<PathBuf>,
    name: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct ThreadPage {
    data: Vec<LocalThread>,
    next_cursor: Option<String>,
}

#[derive(Deserialize)]
struct ThreadRead {
    thread: LocalThread,
}

async fn target(
    home: &Path,
    cwd: &Path,
    session: Option<&str>,
    last: bool,
    all: bool,
    include_exec: bool,
    exec: bool,
) -> Result<Option<LocalThread>> {
    if !last && session.is_none() {
        return Ok(None);
    }
    let mut rpc = Rpc::spawn(home, None, cwd)?;
    rpc.initialize().await?;
    if let Some(id) = session
        && ThreadId::from_string(id).is_ok()
    {
        let response: ThreadRead = rpc
            .request("thread/read", json!({"threadId": id}))
            .await
            .context("Could not load the session to select its account")?;
        return Ok(Some(response.thread));
    }
    let mut cursor: Option<String> = None;
    loop {
        let page: ThreadPage = rpc
            .request(
                "thread/list",
                json!({
                    "sortKey": "updated_at",
                    "limit": 15,
                    "cursor": cursor,
                    "modelProviders": if exec && last { vec!["openai"] } else { vec![] },
                    "searchTerm": session,
                    "currentAccountOnly": false,
                    "cwd": if all || (!exec && session.is_some()) { None } else { Some(cwd) },
                    "sourceKinds": if include_exec {
                        Some(vec!["cli", "vscode", "appServer", "exec"])
                    } else { None },
                }),
            )
            .await?;
        if let Some(name) = session {
            if let Some(thread) = page
                .data
                .into_iter()
                .find(|thread| thread.name.as_deref() == Some(name))
            {
                return Ok(Some(thread));
            }
            cursor = page.next_cursor;
            if cursor.is_none() {
                ensure!(exec, "No local session with that name.");
                return Ok(None);
            }
        } else {
            return Ok(page.data.into_iter().next());
        }
    }
}

fn terminal_label(value: &str) -> String {
    value
        .chars()
        .filter(|character| !character.is_control())
        .take(100)
        .collect()
}

#[derive(Debug)]
enum Availability {
    Ready(i32),
    Exhausted(Vec<i64>),
    Login,
    UsageAuthorizationRejected,
    CredentialRefreshUnavailable,
    Unknown,
}

fn quota_availability(usage: &GetAccountRateLimitsResponse) -> Availability {
    let bucket = usage
        .rate_limits_by_limit_id
        .as_ref()
        .and_then(|buckets| buckets.get("codex"))
        .or_else(|| {
            usage
                .rate_limits
                .limit_id
                .as_deref()
                .is_none_or(|id| id == "codex")
                .then_some(&usage.rate_limits)
        });
    let Some(bucket) = bucket else {
        return Availability::Unknown;
    };
    let windows = bucket.primary.iter().chain(&bucket.secondary);
    let max_used = windows.clone().map(|window| window.used_percent).max();
    if usage.ordinary_usage_allowed == Some(false)
        || max_used.is_some_and(|used| used >= 100)
        || bucket.rate_limit_reached_type.is_some()
    {
        let resets = windows
            .filter(|window| window.used_percent >= 100)
            .filter_map(|window| window.resets_at)
            .collect();
        return Availability::Exhausted(resets);
    }
    match max_used {
        Some(used) if used >= 0 && usage.ordinary_usage_allowed == Some(true) => {
            Availability::Ready(100 - used)
        }
        _ => Availability::Unknown,
    }
}

struct Account {
    alias: String,
    identity: Option<AccountIdentity>,
    status: Availability,
}

fn identity(home: &Path, alias: &str) -> Option<AccountIdentity> {
    let profile = profile_home(home, alias).ok()?;
    let auth = load_auth_dot_json(
        &profile,
        AuthCredentialsStoreMode::File,
        AuthKeyringBackendKind::default(),
    )
    .ok()??;
    if auth
        .auth_mode
        .is_some_and(|mode| mode != codex_protocol::auth::AuthMode::Chatgpt)
    {
        return None;
    }
    let tokens = auth.tokens?;
    Some(AccountIdentity {
        user: tokens.id_token.chatgpt_user_id?,
        workspace: tokens.account_id.or(tokens.id_token.chatgpt_account_id)?,
    })
}

async fn probe(home: &Path, cwd: &Path, alias: String) -> Account {
    let prior = identity(home, &alias);
    let status = match prior.as_ref() {
        Some(identity) => probe_quota(home, cwd, &alias, identity)
            .await
            .unwrap_or(Availability::Unknown),
        None => Availability::Login,
    };
    let current = identity(home, &alias);
    let status = if prior != current {
        Availability::Login
    } else {
        status
    };
    Account {
        alias,
        identity: current,
        status,
    }
}

async fn probe_quota(
    home: &Path,
    cwd: &Path,
    alias: &str,
    identity: &AccountIdentity,
) -> Result<Availability> {
    let login_lock = account_lock(home, alias)?;
    login_lock.try_lock_shared()?;
    let profile = profile_home(home, alias)?;
    let mut rpc = Rpc::spawn(home, Some(alias), cwd)?;
    let usage = tokio::time::timeout(REQUEST_TIMEOUT, async {
        rpc.initialize().await?;
        rpc.request::<GetAccountRateLimitsResponse>(
            "account/rateLimits/read",
            json!({"excludeResetCreditDetails":true}),
        )
        .await
    })
    .await;

    // Retain the helper and its pipes after the usage deadline. Wait for any
    // started exchange to save its credentials, then prevent a new exchange
    // from starting while the helper is being shut down.
    let _refresh_lock = lock_refresh(profile).await?;
    rpc.child.kill().await?;

    let usage = match usage? {
        Ok(usage) => usage,
        Err(error) => match error.downcast::<QuotaAuthError>() {
            Ok(QuotaAuthError::SignInRequired) => return Ok(Availability::Login),
            Ok(QuotaAuthError::CredentialRejected(diagnostic)) => {
                let Some(diagnostic) = diagnostic else {
                    return Ok(Availability::UsageAuthorizationRejected);
                };
                let _ = record_auth_diagnostic(home, alias, &diagnostic);
                return Ok(match diagnostic.recovery.as_str() {
                    "refresh_token_expired"
                    | "refresh_token_reused"
                    | "refresh_token_invalidated"
                    | "refresh_rejected" => Availability::Login,
                    "refresh_unavailable" => Availability::CredentialRefreshUnavailable,
                    _ => Availability::UsageAuthorizationRejected,
                });
            }
            Err(error) => return Err(error),
        },
    };
    ensure!(
        usage
            .account_id
            .as_ref()
            .is_none_or(|account| account == &identity.workspace),
        "Quota response belongs to a different account"
    );
    Ok(quota_availability(&usage))
}

pub(crate) enum Prepared {
    Default,
    Selected(AccountLease),
    Cancel,
    PickerClosed,
}

fn resolve_cwd(path: Option<&Path>) -> Result<PathBuf> {
    let current = std::env::current_dir()?;
    Ok(resolved_path(
        &path.map_or(current.clone(), |path| current.join(path)),
    ))
}

async fn probe_accounts(home: &Path, cwd: &Path, aliases: Vec<String>) -> Vec<Account> {
    futures::future::join_all(aliases.into_iter().map(|alias| probe(home, cwd, alias))).await
}

async fn preferred_account<'a>(
    home: &Path,
    thread: &LocalThread,
    accounts: &'a [Account],
) -> Result<Option<&'a Account>> {
    let previous = thread_account(home, ThreadId::from_string(&thread.id)?)?;
    let expected = match previous.as_ref() {
        Some(bound) => Some(bound.identity.clone()),
        None => creator(thread).await,
    };
    let preferred = accounts.iter().find(|account| {
        expected
            .as_ref()
            .is_some_and(|expected| account.identity.as_ref() == Some(expected))
            && previous
                .as_ref()
                .is_none_or(|bound| bound.alias == account.alias)
    });
    Ok(preferred)
}

async fn select_account<'a>(
    home: &Path,
    thread: Option<&LocalThread>,
    accounts: &'a [Account],
) -> Result<Option<(&'a Account, AccountLease)>> {
    private_dir(&home.join("account-routing"))?;
    if let Some(thread) = thread
        && let Some(account) = preferred_account(home, thread, accounts).await?
        && matches!(account.status, Availability::Ready(_))
    {
        return Ok(Some((account, locked_lease(home, &account.alias)?)));
    }
    pick_new(home, accounts)
}

fn binding(home: &Path, account: &Account) -> Result<ThreadAccount> {
    let identity = account
        .identity
        .clone()
        .context("Selected account has no identity")?;
    ensure!(
        Some(&identity) == self::identity(home, &account.alias).as_ref(),
        "Selected account changed during startup."
    );
    Ok(ThreadAccount {
        alias: account.alias.clone(),
        identity,
    })
}

pub(crate) async fn prepare_exec(cli: &mut codex_exec::Cli) -> Result<Option<AccountLease>> {
    if cli.cloud.enabled
        || cli.cloud.environment.is_some()
        || cli.remote.is_some()
        || cli.remote_auth_token_env.is_some()
        || cli.oss
        || cli.ignore_user_config
    {
        return Ok(None);
    }
    if !chatgpt_routing_allowed() {
        return Ok(None);
    }
    let home = super::find_codex_home()?;
    let Some(config) = RoutingConfig::load(&home)? else {
        return Ok(None);
    };
    if config.accounts.is_empty() && config.folders.is_empty() {
        return Ok(None);
    }
    let cwd = resolve_cwd(cli.cwd.as_deref())?;
    let thread = match &cli.command {
        Some(ExecCommand::Resume(args)) => {
            target(
                &home,
                &cwd,
                args.session_id.as_deref(),
                args.last,
                args.all,
                true,
                true,
            )
            .await?
        }
        Some(ExecCommand::Fork(args)) => Some(
            target(&home, &cwd, Some(&args.session_id), false, true, true, true)
                .await?
                .with_context(|| format!("Session not found: {}", args.session_id))?,
        ),
        _ => None,
    };
    if let Some(thread) = &thread {
        match &mut cli.command {
            Some(ExecCommand::Resume(args)) => {
                args.session_id = Some(thread.id.clone());
                args.last = false;
            }
            Some(ExecCommand::Fork(args)) => args.session_id = thread.id.clone(),
            _ => {}
        }
    }
    let session_cwd = thread.as_ref().map_or(cwd.as_path(), |thread| &thread.cwd);
    if config.accounts_for(session_cwd).is_empty() {
        return Ok(None);
    }
    let aliases = config.session_accounts(&cwd, session_cwd, cli.cwd.is_some());
    ensure!(
        !aliases.is_empty(),
        "No account is enabled for both the session folder and the requested folder."
    );
    let probe_dir = if session_cwd.is_dir() {
        session_cwd
    } else {
        &cwd
    };
    let accounts = probe_accounts(&home, probe_dir, aliases).await;
    let selection = select_account(&home, thread.as_ref(), &accounts).await?;
    let Some((account, lease)) = selection else {
        print_accounts(&accounts);
        bail!("No eligible Codex account has confirmed available usage.");
    };
    activate(
        home.to_path_buf(),
        &account.alias,
        Some(binding(&home, account)?),
        false,
    )?;
    eprintln!("Codex account: {}", account.alias);
    Ok(Some(lease))
}

pub(crate) fn chatgpt_routing_allowed() -> bool {
    codex_login::read_openai_api_key_from_env().is_none()
        && codex_login::read_codex_access_token_from_env().is_none()
        && std::env::var_os(codex_login::CODEX_API_KEY_ENV_VAR).is_none()
        && !codex_login::is_workload_identity_selected()
}

pub(crate) async fn prepare(cli: &mut TuiCli, requested_account: Option<&str>) -> Result<Prepared> {
    let home = match super::find_codex_home() {
        Ok(home) => home,
        Err(_) if requested_account.is_none() => return Ok(Prepared::Default),
        Err(error) => return Err(error.into()),
    };
    let Some(config) = RoutingConfig::load(&home)? else {
        ensure!(
            requested_account.is_none(),
            "Enable the named account in [account_routing] in config.toml first."
        );
        return Ok(Prepared::Default);
    };
    if requested_account.is_none() && config.accounts.is_empty() && config.folders.is_empty() {
        return Ok(Prepared::Default);
    }
    if cli.resume_picker {
        match native_resume_selection(&home).await? {
            NativeSelection::Resume(id) => set_resume_target(cli, id.to_string()),
            NativeSelection::Fresh => cli.resume_picker = false,
            NativeSelection::Closed => return Ok(Prepared::PickerClosed),
        }
    }
    let cwd = resolve_cwd(cli.cwd.as_deref())?;
    let thread = target(
        &home,
        &cwd,
        cli.resume_session_id.as_deref(),
        cli.resume_last,
        cli.resume_show_all,
        cli.resume_include_non_interactive,
        false,
    )
    .await?;
    let session_cwd = thread
        .as_ref()
        .map_or(cwd.as_path(), |thread| thread.cwd.as_path());
    if let Some(alias) = requested_account {
        profile_home(&home, alias)?;
        ensure!(
            config
                .accounts_for(session_cwd)
                .iter()
                .any(|candidate| candidate == alias),
            "Account {alias} is not enabled for this folder."
        );
    }
    if config.accounts_for(session_cwd).is_empty() {
        if let Some(thread) = thread {
            set_resume_target(cli, thread.id);
        }
        return Ok(Prepared::Default);
    }
    let mut aliases = config.session_accounts(&cwd, session_cwd, cli.cwd.is_some());
    if let Some(alias) = requested_account {
        aliases.retain(|candidate| candidate == alias);
    }
    ensure!(
        !aliases.is_empty(),
        "No account is enabled for both the session folder and the requested folder."
    );
    let allow_failover = requested_account.is_none() && aliases.len() > 1;
    let probe_dir = if session_cwd.is_dir() {
        session_cwd
    } else {
        &cwd
    };
    let accounts = probe_accounts(&home, probe_dir, aliases).await;
    let selection = if let Some(alias) = requested_account {
        let account = accounts
            .first()
            .context("Requested account was not checked")?;
        ensure!(
            matches!(account.status, Availability::Ready(_)),
            "Account {alias} is {}.",
            status_label(&account.status)
        );
        select_account(&home, None, &accounts).await?
    } else {
        select_account(&home, thread.as_ref(), &accounts).await?
    };
    let Some((account, lease)) = selection else {
        eprintln!("No eligible Codex account has confirmed available usage.");
        print_accounts(&accounts);
        return Ok(Prepared::Cancel);
    };
    activate(
        home.to_path_buf(),
        &account.alias,
        Some(binding(&home, account)?),
        allow_failover,
    )?;
    if let Some(thread) = thread {
        set_resume_target(cli, thread.id);
    } else {
        cli.resume_last = false;
    }
    cli.no_daemon = true;
    eprintln!("Codex account: {}", account.alias);
    Ok(Prepared::Selected(lease))
}

#[derive(Deserialize, Serialize)]
pub(crate) struct Continuation {
    thread_id: ThreadId,
    cwd: PathBuf,
    account: ThreadAccount,
    attempted: Vec<ThreadAccount>,
    model: String,
    reasoning_effort_override: Option<String>,
}

impl Continuation {
    pub(crate) fn read(path: &Path) -> Result<Self> {
        Ok(serde_json::from_reader(File::open(path)?)?)
    }

    pub(crate) fn prepare(&self, cli: &mut TuiCli) -> Result<AccountLease> {
        let home = super::find_codex_home()?;
        let config = RoutingConfig::load(&home)?.context("Account routing was disabled")?;
        let launch_cwd = resolve_cwd(cli.cwd.as_deref())?;
        let aliases = config.session_accounts(&launch_cwd, &self.cwd, cli.cwd.is_some());
        let alias = &self.account.alias;
        ensure!(
            aliases.contains(alias),
            "Account {alias} is no longer enabled for this session."
        );
        let lease = locked_lease(&home, alias)?;
        ensure!(
            identity(&home, alias).as_ref() == Some(&self.account.identity),
            "The replacement account changed during startup."
        );
        let allow_failover = aliases.into_iter().any(|alias| {
            alias != self.account.alias && !was_attempted(&self.attempted, &home, &alias)
        });
        activate(
            home.to_path_buf(),
            alias,
            Some(self.account.clone()),
            allow_failover,
        )?;

        set_resume_target(cli, self.thread_id.to_string());
        cli.prompt = Some(CONTINUE_PROMPT.to_string());
        cli.images.clear();
        cli.worktree = false;
        cli.no_daemon = true;
        cli.model = Some(self.model.clone());
        if let Some(override_value) = &self.reasoning_effort_override {
            cli.config_overrides
                .raw_overrides
                .push(override_value.clone());
        }
        eprintln!(
            "Codex account: {alias} (resuming with {})",
            terminal_label(&self.model)
        );
        Ok(lease)
    }
}

fn was_attempted(attempted: &[ThreadAccount], home: &Path, alias: &str) -> bool {
    let identity = identity(home, alias);
    attempted
        .iter()
        .any(|account| account.alias == alias || identity.as_ref() == Some(&account.identity))
}

pub(crate) async fn continue_session(
    cli: &TuiCli,
    failure: &AccountRoutingFailure,
    previous: Option<Continuation>,
) -> Result<()> {
    let home = super::find_codex_home()?;
    let config = RoutingConfig::load(&home)?.context("Account routing was disabled")?;
    let current = active_account().context("No routed account is active")?;
    let mut attempted = previous.map_or_else(Vec::new, |launch| launch.attempted);
    attempted.push(current.clone());
    let launch_cwd = resolve_cwd(cli.cwd.as_deref())?;
    let cwd = &failure.cwd;
    eprintln!(
        "Checking other Codex accounts for session {}…",
        failure.thread_id
    );
    let mut aliases = config.session_accounts(&launch_cwd, cwd, cli.cwd.is_some());
    aliases.retain(|alias| !was_attempted(&attempted, &home, alias));
    let mut accounts = probe_accounts(&home, cwd, aliases).await;
    // Recheck identities after probing in case a named login changed during failover.
    accounts.retain(|account| !was_attempted(&attempted, &home, &account.alias));
    let Some((account, lease)) = pick_new(&home, &accounts)? else {
        print_accounts(&accounts);
        bail!("No other eligible Codex account has confirmed available usage.");
    };
    let account_binding = binding(&home, account)?;
    let model = replacement_model(&home, cwd, &account.alias, &failure.model).await;
    let reasoning_effort_override = model
        .as_ref()
        .map(|model| serde_json::to_string(&model.default_reasoning_effort))
        .transpose()?
        .map(|effort| format!("model_reasoning_effort={effort}"));
    let launch = Continuation {
        thread_id: failure.thread_id,
        cwd: cwd.clone(),
        account: account_binding,
        attempted,
        model: model.map_or_else(|| failure.model.clone(), |model| model.model),
        reasoning_effort_override,
    };
    let mut handoff = NamedTempFile::new()?;
    serde_json::to_writer(handoff.as_file_mut(), &launch)?;
    handoff.as_file_mut().flush()?;
    eprintln!(
        "{} is unavailable. Resuming session {} with {}.",
        current.alias, failure.thread_id, account.alias
    );
    // The new process takes its own lease and verifies the account identity before use.
    drop(lease);
    let status = executable(&home, None)?
        .arg(FAILOVER_OPTION)
        .arg(handoff.path())
        .args(original_args())
        .kill_on_drop(true)
        .status()
        .await?;
    ensure!(
        status.success(),
        "The resumed Codex session exited with {status}."
    );
    Ok(())
}

fn original_args() -> impl Iterator<Item = std::ffi::OsString> {
    let mut args = std::env::args_os().skip(1).peekable();
    if args.peek().is_some_and(|arg| arg == FAILOVER_OPTION) {
        args.next();
        args.next();
    }
    args
}

async fn replacement_model(home: &Path, cwd: &Path, alias: &str, current: &str) -> Option<Model> {
    let mut rpc = Rpc::spawn(home, Some(alias), cwd).ok()?;
    let response = async {
        rpc.initialize().await?;
        rpc.request::<ModelListResponse>(
            "model/list",
            json!({"modelProvider": "openai", "includeHidden": false, "limit": 100}),
        )
        .await
    }
    .await;
    let _refresh_lock = lock_refresh(profile_home(home, alias).ok()?).await.ok()?;
    rpc.child.kill().await.ok()?;
    let mut alternatives = response
        .ok()?
        .data
        .into_iter()
        .filter(|model| !model.hidden && model.model != current);
    let first = alternatives.next()?;
    if first.is_default {
        return Some(first);
    }
    alternatives.find(|model| model.is_default).or(Some(first))
}

enum NativeSelection {
    Fresh,
    Resume(ThreadId),
    Closed,
}

async fn native_resume_selection(home: &Path) -> Result<NativeSelection> {
    // The native picker runs in its own process so its terminal and auth setup
    // are closed before the selected account starts a new app server.
    let result = NamedTempFile::new()?;
    let status = executable(home, None)?
        .args(std::env::args_os().skip(1))
        .env(PICKER_RESULT_ENV, result.path())
        .kill_on_drop(true)
        .status()
        .await?;
    ensure!(status.success(), "The Codex session picker could not open.");
    let value = fs::read_to_string(result.path())?;
    match value.trim() {
        "" => Ok(NativeSelection::Closed),
        "new" => Ok(NativeSelection::Fresh),
        value => Ok(NativeSelection::Resume(ThreadId::from_string(value)?)),
    }
}

fn set_resume_target(cli: &mut TuiCli, id: String) {
    cli.resume_session_id = Some(id);
    cli.resume_picker = false;
    cli.resume_last = false;
}

async fn creator(thread: &LocalThread) -> Option<AccountIdentity> {
    let meta = codex_rollout::read_session_meta_line(thread.path.as_ref()?)
        .await
        .ok()?
        .meta;
    if meta.id.to_string() != thread.id {
        return None;
    }
    Some(AccountIdentity {
        user: meta.creator_user_id?,
        workspace: meta.creator_account_id?,
    })
}

fn private_dir(path: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(path)
}

fn pick_new<'a>(
    home: &Path,
    accounts: &'a [Account],
) -> Result<Option<(&'a Account, AccountLease)>> {
    let _lock = selection_lock(home)?;
    let mut best = None;
    for account in accounts {
        let Availability::Ready(remaining) = account.status else {
            continue;
        };
        let count = lease_count(home, &account.alias)?;
        let score = (remaining, std::cmp::Reverse(count));
        if best
            .as_ref()
            .is_none_or(|(best_score, _)| score > *best_score)
        {
            best = Some((score, account));
        }
    }
    best.map(|(_, account)| Ok((account, lease(home, &account.alias)?)))
        .transpose()
}

fn selection_lock(home: &Path) -> Result<File> {
    let lock = OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(home.join("account-routing/selection.lock"))?;
    lock.lock()?;
    Ok(lock)
}

fn locked_lease(home: &Path, alias: &str) -> Result<AccountLease> {
    let _lock = selection_lock(home)?;
    lease(home, alias)
}

fn leases(home: &Path, alias: &str) -> Result<PathBuf> {
    let dir = profile_home(home, alias)?.join("sessions");
    private_dir(&dir)?;
    Ok(dir)
}

pub(crate) struct AccountLease {
    _counting_file: NamedTempFile,
    _login_lock: File,
}

fn account_lock(home: &Path, alias: &str) -> Result<File> {
    let profile = profile_home(home, alias)?;
    private_dir(&profile)?;
    Ok(OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(profile.join("login.lock"))?)
}

fn lease(home: &Path, alias: &str) -> Result<AccountLease> {
    let login_lock = account_lock(home, alias)?;
    login_lock
        .try_lock_shared()
        .map_err(|error| anyhow::anyhow!("The login for {alias} is changing: {error}"))?;
    let lease = tempfile::Builder::new()
        .prefix("lease-")
        .tempfile_in(leases(home, alias)?)?;
    lease.as_file().lock()?;
    Ok(AccountLease {
        _counting_file: lease,
        _login_lock: login_lock,
    })
}

fn lease_count(home: &Path, alias: &str) -> Result<usize> {
    let mut count = 0;
    for entry in fs::read_dir(leases(home, alias)?)? {
        let entry = entry?;
        if !entry.file_name().to_string_lossy().starts_with("lease-") {
            continue;
        }
        let path = entry.path();
        let Ok(file) = File::open(&path) else {
            continue;
        };
        match file.try_lock_shared() {
            Ok(()) => {
                drop(file);
                if let Err(error) = fs::remove_file(path)
                    && error.kind() != io::ErrorKind::NotFound
                {
                    return Err(error.into());
                }
            }
            Err(std::fs::TryLockError::WouldBlock) => count += 1,
            Err(std::fs::TryLockError::Error(error)) => return Err(error.into()),
        }
    }
    Ok(count)
}

fn status_label(status: &Availability) -> String {
    match status {
        Availability::Ready(remaining) => format!("{remaining}% available in its tightest window"),
        Availability::Exhausted(resets) => {
            let resets = resets
                .iter()
                .filter_map(|time| chrono::DateTime::from_timestamp(*time, 0))
                .map(|time| {
                    time.with_timezone(&chrono::Local)
                        .format("%F %R %Z")
                        .to_string()
                })
                .collect::<Vec<_>>();
            if resets.is_empty() {
                "at its usage limit".to_string()
            } else {
                format!("at its usage limit (reset: {})", resets.join(", "))
            }
        }
        Availability::Login => "signed out or needs a new login".to_string(),
        Availability::UsageAuthorizationRejected => {
            "usage unavailable (server rejected the credential)".to_string()
        }
        Availability::CredentialRefreshUnavailable => {
            "usage unavailable (credential refresh temporarily unavailable)".to_string()
        }
        Availability::Unknown => "usage unavailable".to_string(),
    }
}

fn print_accounts(accounts: &[Account]) {
    for (index, account) in accounts.iter().enumerate() {
        eprintln!(
            "  {}. {} | {}",
            index + 1,
            account.alias,
            status_label(&account.status)
        );
    }
}

fn executable(home: &Path, alias: Option<&str>) -> Result<Command> {
    let mut command = Command::new(std::env::current_exe()?);
    command.env("CODEX_HOME", home).env_remove(PROFILE_ENV);
    if alias.is_some() {
        command
            .env_remove(codex_login::OPENAI_API_KEY_ENV_VAR)
            .env_remove(codex_login::CODEX_API_KEY_ENV_VAR)
            .env_remove(codex_login::CODEX_ACCESS_TOKEN_ENV_VAR);
    }
    if let Some(alias) = alias {
        command.env(PROFILE_ENV, alias);
    }
    Ok(command)
}

#[derive(Debug)]
enum QuotaAuthError {
    SignInRequired,
    CredentialRejected(Option<QuotaDiagnostic>),
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct QuotaDiagnostic {
    code: String,
    recovery: String,
    request_id: Option<String>,
}

fn record_auth_diagnostic(home: &Path, alias: &str, diagnostic: &QuotaDiagnostic) -> Result<()> {
    let directory = home.join("account-routing");
    private_dir(&directory)?;
    let mut options = OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut record = serde_json::to_vec(&json!({
        "timestamp": chrono::Utc::now().to_rfc3339(),
        "account": alias,
        "failure": diagnostic,
    }))?;
    record.push(b'\n');
    options
        .open(directory.join("auth-diagnostics.jsonl"))?
        .write_all(&record)?;
    Ok(())
}

impl std::fmt::Display for QuotaAuthError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(match self {
            Self::SignInRequired => "ChatGPT authentication required",
            Self::CredentialRejected(_) => "The usage service rejected the credential",
        })
    }
}

impl std::error::Error for QuotaAuthError {}

struct Rpc {
    child: Child,
    input: ChildStdin,
    output: BufReader<ChildStdout>,
    id: u64,
}

impl Rpc {
    fn spawn(home: &Path, alias: Option<&str>, cwd: &Path) -> Result<Self> {
        let mut child = executable(home, alias)?
            .args(["app-server", "--listen", "stdio://"])
            .current_dir(cwd)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()?;
        let input = child.stdin.take().context("App Server stdin unavailable")?;
        let output = BufReader::new(
            child
                .stdout
                .take()
                .context("App Server stdout unavailable")?,
        );
        Ok(Self {
            child,
            input,
            output,
            id: 0,
        })
    }

    async fn initialize(&mut self) -> Result<()> {
        let _: Value = self
            .request(
                "initialize",
                json!({"clientInfo":{"name":"codex-account-routing","version":"1"}}),
            )
            .await?;
        self.send(json!({"method":"initialized"})).await
    }

    async fn send(&mut self, value: Value) -> Result<()> {
        let mut message = serde_json::to_vec(&value)?;
        message.push(b'\n');
        self.input.write_all(&message).await?;
        self.input.flush().await?;
        Ok(())
    }

    async fn request<T: DeserializeOwned>(&mut self, method: &str, params: Value) -> Result<T> {
        self.id += 1;
        let id = self.id;
        tokio::time::timeout(REQUEST_TIMEOUT, async {
            self.send(json!({"id":id,"method":method,"params":params}))
                .await?;
            let mut line = String::new();
            loop {
                line.clear();
                ensure!(
                    self.output.read_line(&mut line).await? != 0,
                    "App Server disconnected while calling {method}."
                );
                let message: Value = serde_json::from_str(&line)?;
                if message.get("id").and_then(Value::as_u64) == Some(id) {
                    if method == "account/rateLimits/read" {
                        if message
                            .pointer("/error/data/quotaCredentialRejected")
                            .and_then(Value::as_bool)
                            == Some(true)
                        {
                            let diagnostic = message
                                .pointer("/error/data/credentialDiagnostic")
                                .and_then(|value| serde_json::from_value(value.clone()).ok());
                            return Err(QuotaAuthError::CredentialRejected(diagnostic).into());
                        }
                        if message
                            .pointer("/error/message")
                            .and_then(Value::as_str)
                            .is_some_and(|message| {
                                message.starts_with("codex account authentication required")
                                    || message.starts_with("chatgpt authentication required")
                            })
                        {
                            return Err(QuotaAuthError::SignInRequired.into());
                        }
                    }
                    let result = message
                        .get("result")
                        .with_context(|| format!("App Server could not complete {method}."))?;
                    return Ok(serde_json::from_value(result.clone())?);
                }
            }
        })
        .await
        .context("App Server request timed out")?
    }
}
