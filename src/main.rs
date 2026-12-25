use std::{collections::HashMap, net::SocketAddr, path::PathBuf};

use clap::{CommandFactory, Parser, Subcommand};
use clap_complete::Shell;
use scorpiofs::{cli, doctor};

/// Scorpio: fixed snapshot workspaces with private writable layers.
#[derive(Parser, Debug)]
#[command(name = "scorpio", author, version, about, long_about = None)]
struct Cli {
    /// Path to the configuration file.
    #[arg(short, long, default_value = "scorpio.toml", global = true)]
    config_path: String,

    /// HTTP bind address for the v3 workspace daemon.
    #[arg(long, default_value = "127.0.0.1:2725", global = true)]
    http_addr: SocketAddr,

    /// Log filter directive (e.g. "info", "scorpio=debug"). Overrides
    /// SCORPIO_LOG, RUST_LOG, and the config `log_level`.
    #[arg(long, global = true)]
    log_level: Option<String>,

    /// Override the MST/2 service URL for this invocation.
    #[arg(long, global = true)]
    mst2_base_url: Option<String>,

    /// Override the v3 workspace store path for this invocation.
    #[arg(long, global = true)]
    store_path: Option<String>,

    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand, Debug)]
enum Commands {
    /// Run the workspace HTTP control daemon. Mounts are created by explicit requests.
    Serve {
        /// Aggregate actual mount/CAS work as numeric checkpoints; no paths or bodies.
        #[arg(long)]
        workspace_read_profile: bool,
        /// Learn verified subdirectory hints in the background or in memory for live peers (best effort).
        #[arg(long)]
        workspace_async_hints: bool,
        /// Write bounded workspace binding evidence to a new absolute JSONL file.
        #[arg(long, requires = "workspace_observation_run_id")]
        workspace_observation_jsonl: Option<PathBuf>,
        /// Canonical non-nil UUID identifying this observation run.
        #[arg(long, requires = "workspace_observation_jsonl")]
        workspace_observation_run_id: Option<String>,
    },
    /// Control workspaces through the daemon that owns their mounts.
    Workspace {
        /// Daemon base URL.
        #[arg(long, default_value = "http://127.0.0.1:2725", global = true)]
        endpoint: String,
        #[command(subcommand)]
        action: WorkspaceAction,
    },
    /// Export a private, non-revocable copy as a kernel-readable Nydus EROFS image.
    #[cfg(target_os = "linux")]
    Image {
        /// Canonical monorepo scope. Every call authorizes online, even when reusing.
        scope: String,
        /// Fixed namespace view ID. Omit to resolve latest once.
        #[arg(long)]
        view_id: Option<String>,
        /// Existing absolute directory owned by this user with mode 0700.
        #[arg(long)]
        cache_dir: PathBuf,
        /// Absolute path to a trusted Nydus v3 executable.
        #[arg(long)]
        nydus: PathBuf,
    },
    /// Export changes between two authorized MST/2 views, leaving the old checkout intact.
    #[cfg(target_os = "linux")]
    Delta {
        /// Same canonical scope used for the base image.
        scope: String,
        #[arg(long)]
        from_view: String,
        /// Exact snapshot currently mounted by the caller.
        #[arg(long)]
        base_snapshot: String,
        #[arg(long)]
        view_id: String,
        /// New directory beneath an absolute, owner-only parent.
        #[arg(long)]
        output: PathBuf,
    },
    /// Inspect or validate configuration.
    Config {
        #[command(subcommand)]
        action: ConfigAction,
    },
    /// Run environment diagnostics (FUSE provider, directories, mega server).
    Doctor,
    /// Generate a shell completion script (bash, zsh, fish, ...).
    Completions {
        /// Target shell.
        shell: Shell,
    },
}

#[derive(Subcommand, Debug)]
enum WorkspaceAction {
    /// Create a new workspace; the previous workspace stays fixed.
    Create {
        /// Canonical monorepo scope, such as /project.
        scope: String,
        /// Fixed namespace view ID. Omit to resolve latest once.
        #[arg(long)]
        view_id: Option<String>,
        /// Start full hydration in the background.
        #[arg(long)]
        full: bool,
    },
    /// List workspaces owned by the daemon.
    List,
    /// Observe mount, hydration, dirty, lease and local-pin state.
    Status { id: String },
    /// Hydrate the existing fixed snapshot.
    Hydrate { id: String },
    /// Cancel and join the workspace's hydration task.
    CancelHydrate { id: String },
    /// Release this workspace's local pin.
    ReleaseLocalPin { id: String },
    /// Destroy a workspace. Dirty contents are preserved by default.
    Destroy {
        id: String,
        /// Explicitly discard dirty upper contents.
        #[arg(long)]
        discard_dirty: bool,
    },
}

impl WorkspaceAction {
    fn into_command(self) -> cli::WorkspaceCommand {
        match self {
            Self::Create {
                scope,
                view_id,
                full,
            } => cli::WorkspaceCommand::Create {
                scope,
                view_id,
                full,
            },
            Self::List => cli::WorkspaceCommand::List,
            Self::Status { id } => cli::WorkspaceCommand::Status { id },
            Self::Hydrate { id } => cli::WorkspaceCommand::Hydrate { id },
            Self::CancelHydrate { id } => cli::WorkspaceCommand::CancelHydrate { id },
            Self::ReleaseLocalPin { id } => cli::WorkspaceCommand::ReleaseLocalPin { id },
            Self::Destroy { id, discard_dirty } => {
                cli::WorkspaceCommand::Destroy { id, discard_dirty }
            }
        }
    }
}

#[derive(Subcommand, Debug)]
enum ConfigAction {
    /// Write a configuration template to a file.
    Init {
        /// Output path.
        #[arg(default_value = "scorpio.toml")]
        path: String,
        /// Overwrite an existing file.
        #[arg(long)]
        force: bool,
    },
    /// Offline-validate a configuration file, reporting all problems.
    Validate,
    /// Print the effective (merged) configuration.
    Show,
    /// Emit runtime paths for the release installer.
    #[command(hide = true)]
    InstallerPaths,
}

#[tokio::main]
async fn main() {
    let cli = Cli::parse();

    // Workspace clients require only the daemon URL. They must not initialize
    // local storage or construct a second lifecycle owner.
    let cli = match cli {
        Cli {
            command: Commands::Workspace { endpoint, action },
            ..
        } => {
            std::process::exit(cli::workspace_request(&endpoint, action.into_command()).await);
        }
        cli => cli,
    };
    let mut overrides = HashMap::new();
    if let Some(value) = &cli.mst2_base_url {
        overrides.insert("mst2_base_url".to_owned(), value.clone());
    }
    if let Some(value) = &cli.store_path {
        overrides.insert("store_path".to_owned(), value.clone());
    }
    if let Some(value) = &cli.log_level {
        // Resolve the CLI value before parsing the persisted file so a stale
        // or malformed configured level cannot shadow the explicit override.
        overrides.insert("log_level".to_owned(), value.clone());
    }

    // These commands need neither a loaded config nor logging; handle them
    // before `cli::init` so they work even when the config is missing/invalid.
    match &cli.command {
        Commands::Completions { shell } => {
            let mut cmd = Cli::command();
            clap_complete::generate(*shell, &mut cmd, "scorpio", &mut std::io::stdout());
            return;
        }
        Commands::Config {
            action: ConfigAction::Init { path, force },
        } => {
            std::process::exit(cli::config_init(path, *force));
        }
        Commands::Config {
            action: ConfigAction::Validate,
        } => {
            std::process::exit(cli::config_validate(&cli.config_path, overrides.clone()));
        }
        Commands::Config {
            action: ConfigAction::InstallerPaths,
        } => {
            std::process::exit(cli::config_installer_paths(
                &cli.config_path,
                overrides.clone(),
            ));
        }
        _ => {}
    }

    if let Err(code) = cli::init(&cli.config_path, cli.log_level.as_deref(), overrides) {
        std::process::exit(code);
    }

    if !cli.http_addr.ip().is_loopback() {
        tracing::warn!(
            http_addr = %cli.http_addr,
            "workspace HTTP control plane is bound to a non-loopback address without authentication"
        );
    }

    let code = match cli.command {
        Commands::Serve {
            workspace_read_profile,
            workspace_async_hints,
            workspace_observation_jsonl,
            workspace_observation_run_id,
        } => {
            let observation = workspace_observation_jsonl
                .zip(workspace_observation_run_id)
                .map(|(path, run_id)| cli::ObservationFileOptions { path, run_id });
            cli::serve_with_options(
                cli.http_addr,
                observation,
                workspace_read_profile,
                workspace_async_hints,
            )
            .await
        }
        Commands::Workspace { .. } => unreachable!("workspace handled before config init"),
        Commands::Config {
            action: ConfigAction::Show,
        } => cli::config_show(),
        Commands::Config { .. } => {
            unreachable!("config init/validate/installer-paths handled before config init")
        }
        #[cfg(target_os = "linux")]
        Commands::Image {
            scope,
            view_id,
            cache_dir,
            nydus,
        } => cli::nydus::run(scope, view_id, cache_dir, nydus).await,
        #[cfg(target_os = "linux")]
        Commands::Delta {
            scope,
            from_view,
            base_snapshot,
            view_id,
            output,
        } => cli::nydus::delta::run(scope, from_view, base_snapshot, view_id, output).await,
        Commands::Doctor => doctor::run().await,
        Commands::Completions { .. } => unreachable!("handled before config init"),
    };

    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_http_addr_is_loopback() {
        let parsed = Cli::try_parse_from(["scorpio", "serve"]).unwrap();
        assert_eq!(parsed.http_addr, "127.0.0.1:2725".parse().unwrap());
        assert!(parsed.http_addr.ip().is_loopback());
    }

    #[test]
    fn read_profiling_requires_its_explicit_serve_flag_and_no_observation_file() {
        for (args, expected) in [
            (vec!["scorpio", "serve"], false),
            (vec!["scorpio", "serve", "--workspace-read-profile"], true),
        ] {
            let parsed = Cli::try_parse_from(args).unwrap();
            match parsed.command {
                Commands::Serve {
                    workspace_read_profile,
                    workspace_async_hints,
                    workspace_observation_jsonl,
                    workspace_observation_run_id,
                } => {
                    assert_eq!(workspace_read_profile, expected);
                    assert!(!workspace_async_hints);
                    assert!(workspace_observation_jsonl.is_none());
                    assert!(workspace_observation_run_id.is_none());
                }
                _ => panic!("serve flag selected a different command"),
            }
        }
        assert!(Cli::try_parse_from(["scorpio", "doctor", "--workspace-read-profile"]).is_err());
        assert!(matches!(
            Cli::try_parse_from(["scorpio", "serve", "--workspace-async-hints"])
                .unwrap()
                .command,
            Commands::Serve {
                workspace_async_hints: true,
                workspace_read_profile: false,
                ..
            }
        ));
        assert!(Cli::try_parse_from(["scorpio", "doctor", "--workspace-async-hints"]).is_err());
    }
}
