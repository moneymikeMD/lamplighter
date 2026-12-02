// SPDX-License-Identifier: Apache-2.0

//! `lampl serve`: the versioned HTTP API that owns migrations, embedding, ranking and API-key auth.

mod auth;
mod error;
mod handlers;
mod health;
mod worker;

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::Router;
use axum::extract::{DefaultBodyLimit, Request};
use axum::http::HeaderValue;
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use lampl_embed::{
    EmbedError, Embedder, EndpointEmbedder, EndpointKind, LocalConfig, LocalEmbedder, Truncator,
    prepare_tokenizer,
};
use lampl_store_pg::PgStore;

pub use auth::{
    KeyEntry, KeyError, KeyStore, Projects, Scope, add_key, add_scoped_key, generate_key, hash_key,
    list_entries, list_keys, revoke_key,
};
pub use health::EmbedStatus;
pub use worker::{WorkerError, embed_pending, probe, probe_bounded};

use error::ApiError;

/// The explicit API compatibility integer; bump it on any breaking change to `/v1` semantics, independent of the crate semver.
pub const API_VERSION: u32 = 1;
pub const API_VERSION_HEADER: &str = "x-lampl-api-version";

const IMPORT_LIMIT: usize = 256 * 1024 * 1024;

pub type SharedEmbedder = Arc<dyn Embedder + Send + Sync>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EmbedMode {
    InProcess,
    Endpoint,
}

impl EmbedMode {
    pub fn as_str(self) -> &'static str {
        match self {
            EmbedMode::InProcess => "in-process",
            EmbedMode::Endpoint => "endpoint",
        }
    }
}

pub struct AppState {
    pub(crate) store: PgStore,
    pub(crate) embedder: SharedEmbedder,
    pub(crate) embed_mode: EmbedMode,
    pub(crate) embed_truncation: std::sync::OnceLock<String>,
    pub(crate) keys: KeyStore,
    pub(crate) embed_status: EmbedStatus,
    pub(crate) min_coverage: f64,
    pub(crate) failed: std::sync::Mutex<std::collections::HashMap<uuid::Uuid, worker::FailedRow>>,
    pub(crate) last_retry: std::sync::Mutex<std::time::Instant>,
    pub(crate) global_projects: std::sync::RwLock<Vec<String>>,
}

impl std::fmt::Debug for AppState {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AppState")
            .field("embed_mode", &self.embed_mode)
            .field("min_coverage", &self.min_coverage)
            .finish_non_exhaustive()
    }
}

impl AppState {
    pub fn new(
        store: PgStore,
        embedder: SharedEmbedder,
        embed_mode: EmbedMode,
        keys: KeyStore,
        min_coverage: f64,
    ) -> Arc<Self> {
        Arc::new(AppState {
            store,
            embedder,
            embed_mode,
            embed_truncation: std::sync::OnceLock::new(),
            keys,
            embed_status: EmbedStatus::new(),
            min_coverage,
            failed: std::sync::Mutex::default(),
            last_retry: std::sync::Mutex::new(std::time::Instant::now()),
            global_projects: std::sync::RwLock::new(
                lampl_core::DEFAULT_GLOBAL_PROJECTS
                    .iter()
                    .map(|s| (*s).to_owned())
                    .collect(),
            ),
        })
    }

    /// Records the endpoint embedder's input cut (`tokens:512` or `chars:1500`) for `/health`; set once, and left unset in in-process mode.
    pub fn set_embed_truncation(&self, mode: &str) {
        let _ = self.embed_truncation.set(mode.to_owned());
    }

    /// Sets the projects every scoped recall also searches (`general` until set).
    pub fn set_global_projects(&self, projects: Vec<String>) {
        *self
            .global_projects
            .write()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = projects;
    }

    pub(crate) fn global_projects(&self) -> Vec<String> {
        self.global_projects
            .read()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .clone()
    }
}

async fn version_header(req: Request, next: Next) -> Response {
    let mut resp = next.run(req).await;
    resp.headers_mut()
        .insert(API_VERSION_HEADER, HeaderValue::from(API_VERSION));
    resp
}

async fn livez() -> axum::Json<serde_json::Value> {
    axum::Json(serde_json::json!({ "status": "alive" }))
}

async fn fallback() -> Response {
    ApiError::not_found().into_response()
}

pub fn router(state: Arc<AppState>) -> Router {
    use handlers::{
        create_link, delete_memory, export, get_memory, import, list_memories, recall, related,
        store_memory,
    };
    let v1 = Router::new()
        .route("/memories", post(store_memory).get(list_memories))
        .route("/memories/{id}", get(get_memory).delete(delete_memory))
        .route("/memories/{id}/related", get(related))
        .route("/recall", post(recall))
        .route("/links", post(create_link))
        .route("/embed/retry-failed", post(health::retry_failed))
        .route("/export", get(export))
        .route(
            "/import",
            post(import).layer(DefaultBodyLimit::max(IMPORT_LIMIT)),
        )
        .layer(middleware::from_fn_with_state(
            Arc::clone(&state),
            auth::require_key,
        ));
    let health =
        Router::new()
            .route("/health", get(health::health))
            .layer(middleware::from_fn_with_state(
                Arc::clone(&state),
                auth::require_key,
            ));
    Router::new()
        .route("/livez", get(livez))
        .merge(health)
        .nest("/v1", v1)
        .fallback(fallback)
        .layer(middleware::from_fn(version_header))
        .with_state(state)
}

/// Stands in for an embedder that could not be built, so the server starts and `/health` says so.
struct UnavailableEmbedder {
    reason: String,
}

impl Embedder for UnavailableEmbedder {
    fn embed(&self, _texts: &[&str]) -> Result<Vec<Vec<f32>>, EmbedError> {
        Err(EmbedError::Load(self.reason.clone()))
    }
    fn dim(&self) -> usize {
        lampl_embed::DIM
    }
    fn model_id(&self) -> &str {
        lampl_embed::DEFAULT_REPO_ID
    }
    fn model_digest(&self) -> &str {
        "unavailable"
    }
}

#[derive(clap::Args, Debug)]
pub struct Args {
    /// Address to listen on
    #[arg(long, default_value = "127.0.0.1:7878")]
    listen: SocketAddr,
    /// Postgres URL (default: $LAMPL_DATABASE_URL; prefer the environment so the password stays out of argv)
    #[arg(long)]
    database_url: Option<String>,
    /// File of `<client> <sha256-hex> [read=..] [write=..] [delete=..]` lines (default: $LAMPL_KEYS_FILE); manage with `lampl serve keys`
    #[arg(long)]
    keys_file: Option<PathBuf>,
    /// Use an HTTP embedding endpoint instead of the in-process model
    #[arg(long)]
    embed_endpoint: Option<String>,
    /// Endpoint protocol: openai or ollama
    #[arg(long, default_value = "openai")]
    embed_endpoint_kind: String,
    /// Model name sent to the endpoint
    #[arg(long, default_value = lampl_embed::DEFAULT_REPO_ID)]
    embed_model: String,
    /// With --embed-endpoint: download the model's tokenizer.json (about 11 MB) if it is not cached, so input is cut at exactly 512 tokens
    #[arg(long, requires = "embed_endpoint")]
    fetch_tokenizer: bool,
    /// /health reports degraded below this vector coverage (0..=1)
    #[arg(long, default_value_t = 0.95)]
    min_coverage: f64,
    /// Seconds between background embedding sweeps
    #[arg(long, default_value_t = 5)]
    embed_interval_secs: u64,
    /// A project every scoped recall also searches; repeat for more (default: $LAMPL_GLOBAL_PROJECTS, else `general`; pass `--global-project ''` for none)
    #[arg(long = "global-project", value_name = "PROJECT")]
    global_projects: Vec<String>,
}

#[derive(clap::Args, Debug)]
#[command(args_conflicts_with_subcommands = true)]
pub struct Cmd {
    #[command(subcommand)]
    keys: Option<Sub>,
    #[command(flatten)]
    serve: Args,
}

#[derive(clap::Subcommand, Debug)]
enum Sub {
    /// Manage per-client API keys in the keys file
    Keys {
        /// Keys file (default: $LAMPL_KEYS_FILE)
        #[arg(long, global = true)]
        keys_file: Option<PathBuf>,
        #[command(subcommand)]
        action: KeysAction,
    },
}

#[derive(clap::Subcommand, Debug)]
enum KeysAction {
    /// Create a key for a client; the key is printed once and only its hash is stored. With no scope flag the key is unscoped (reads, writes and deletes everywhere)
    Add {
        name: String,
        /// Projects the key may read, comma-separated, or `*` for all; with any scope flag, omitted means none
        #[arg(long, value_name = "PROJECTS|*")]
        read: Option<String>,
        /// Projects the key may write (store and link), comma-separated, or `*`; with any scope flag, omitted means none
        #[arg(long, value_name = "PROJECTS|*")]
        write: Option<String>,
        /// Let the key delete memories it can write
        #[arg(long)]
        delete: bool,
    },
    /// List clients and their scopes
    List,
    /// Revoke a client's key
    Revoke { name: String },
}

fn keys_command(keys_file: Option<PathBuf>, action: &KeysAction) -> Result<(), String> {
    let path = keys_file
        .or_else(|| std::env::var_os("LAMPL_KEYS_FILE").map(PathBuf::from))
        .ok_or("no keys file: set LAMPL_KEYS_FILE or pass --keys-file")?;
    match action {
        KeysAction::Add {
            name,
            read,
            write,
            delete,
        } => {
            let scope = if read.is_none() && write.is_none() && !delete {
                None
            } else {
                let mut s = Scope::none();
                if let Some(r) = read {
                    s.read = Projects::parse(r).map_err(|e| e.to_string())?;
                }
                if let Some(w) = write {
                    s.write = Projects::parse(w).map_err(|e| e.to_string())?;
                }
                s.delete = *delete;
                Some(s)
            };
            let key = add_scoped_key(&path, name, scope.as_ref()).map_err(|e| e.to_string())?;
            println!("{key}");
            eprintln!("key for `{name}` created; this is the only time it is shown");
        }
        KeysAction::List => {
            for entry in list_entries(&path).map_err(|e| e.to_string())? {
                println!("{entry}");
            }
        }
        KeysAction::Revoke { name } => {
            revoke_key(&path, name).map_err(|e| e.to_string())?;
            eprintln!("key for `{name}` revoked");
        }
    }
    Ok(())
}

fn build_embedder(args: &Args) -> Result<(SharedEmbedder, EmbedMode, Option<String>), String> {
    if let Some(url) = &args.embed_endpoint {
        let kind = match args.embed_endpoint_kind.as_str() {
            "openai" => EndpointKind::OpenAi,
            "ollama" => EndpointKind::Ollama,
            other => {
                return Err(format!(
                    "unknown --embed-endpoint-kind `{other}`; expected openai or ollama"
                ));
            }
        };
        let key = std::env::var("LAMPL_EMBED_API_KEY").ok();
        let e = EndpointEmbedder::new(kind, url, &args.embed_model, key);
        let e = match endpoint_truncator(args.fetch_tokenizer)? {
            Some(t) => e.with_truncator(t),
            None => e,
        };
        let truncation = e.truncator().describe();
        tracing::info!(truncation = %truncation, "endpoint embedder input truncation");
        return Ok((Arc::new(e), EmbedMode::Endpoint, Some(truncation)));
    }
    let embedder: SharedEmbedder = match LocalEmbedder::load(&LocalConfig::default()) {
        Ok(e) => Arc::new(e),
        Err(e) => {
            tracing::error!(error = %e, "in-process embedder unavailable; serving full-text only");
            Arc::new(UnavailableEmbedder {
                reason: e.to_string(),
            })
        }
    };
    Ok((embedder, EmbedMode::InProcess, None))
}

/// The cached Qwen3 tokenizer, fetched first when `fetch` is set; `None` (with a warning) leaves the character cap in place.
fn endpoint_truncator(fetch: bool) -> Result<Option<Truncator>, String> {
    let cfg = LocalConfig::default();
    if fetch {
        prepare_tokenizer(&cfg).map_err(|e| format!("--fetch-tokenizer: {e}"))?;
    }
    match Truncator::cached(&cfg) {
        Some(Ok(t)) => Ok(Some(t)),
        Some(Err(e)) => {
            tracing::warn!(error = %e, "cached tokenizer unreadable; truncating endpoint input by characters");
            Ok(None)
        }
        None => {
            tracing::warn!(
                cache = %cfg.cache_dir.display(),
                "tokenizer not cached; truncating endpoint input by characters (run once with --fetch-tokenizer for exact 512-token truncation)"
            );
            Ok(None)
        }
    }
}

pub fn run(cmd: Cmd) -> Result<(), String> {
    if let Some(Sub::Keys { keys_file, action }) = cmd.keys {
        return keys_command(keys_file, &action);
    }
    serve(cmd.serve)
}

fn log_ansi(stderr_is_terminal: bool, no_color: Option<&std::ffi::OsStr>) -> bool {
    stderr_is_terminal && no_color.is_none_or(std::ffi::OsStr::is_empty)
}

fn serve(args: Args) -> Result<(), String> {
    use std::io::IsTerminal;
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_ansi(log_ansi(
            std::io::stderr().is_terminal(),
            std::env::var_os("NO_COLOR").as_deref(),
        ))
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env().unwrap_or_else(|_| "info".into()),
        )
        .try_init()
        .ok();
    if !(0.0..=1.0).contains(&args.min_coverage) {
        return Err("--min-coverage must be between 0 and 1".to_owned());
    }
    let database_url = args
        .database_url
        .clone()
        .or_else(|| std::env::var("LAMPL_DATABASE_URL").ok())
        .ok_or("no database URL: set LAMPL_DATABASE_URL or pass --database-url")?;
    lampl_store_pg::check_database_url(&database_url)?;
    let keys_path = args
        .keys_file
        .clone()
        .or_else(|| std::env::var_os("LAMPL_KEYS_FILE").map(PathBuf::from))
        .ok_or("no keys file: set LAMPL_KEYS_FILE or pass --keys-file (refusing to serve unauthenticated)")?;
    let keys = KeyStore::open(&keys_path).map_err(|e| e.to_string())?;
    let rt = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    rt.block_on(async move {
        let store = PgStore::connect(&database_url).await.map_err(|e| format!("database: {e}"))?;
        let found = store.schema_version().await.map_err(|e| e.to_string())?;
        let known = PgStore::supported_schema_version();
        if found > known {
            return Err(format!(
                "database schema version {found} is newer than this build understands ({known}); upgrade lampl"
            ));
        }
        let (embedder, mode, truncation) = {
            let args = &args;
            tokio::task::block_in_place(|| build_embedder(args))?
        };
        let state = AppState::new(store, embedder, mode, keys, args.min_coverage);
        if let Some(t) = &truncation {
            state.set_embed_truncation(t);
        }
        let globals = if args.global_projects.is_empty() {
            lampl_core::global_projects_from_env()
        } else {
            lampl_core::parse_global_projects(&args.global_projects.join(","))
        };
        tracing::info!(global_projects = ?globals, "scoped recall also searches these projects");
        state.set_global_projects(globals);
        probe(&state).await;
        tokio::spawn(worker::run(
            Arc::clone(&state),
            Duration::from_secs(args.embed_interval_secs.max(1)),
        ));
        let listener = tokio::net::TcpListener::bind(args.listen)
            .await
            .map_err(|e| format!("bind {}: {e}", args.listen))?;
        tracing::info!(listen = %args.listen, schema = found, api_version = API_VERSION, embed_mode = mode.as_str(), "lampl serve ready");
        axum::serve(listener, router(state))
            .with_graceful_shutdown(async {
                let _ = tokio::signal::ctrl_c().await;
            })
            .await
            .map_err(|e| e.to_string())
    })
}

#[cfg(test)]
mod log_ansi_tests {
    use super::log_ansi;
    use std::ffi::OsStr;

    #[test]
    fn colour_only_on_a_terminal_without_no_color() {
        assert!(log_ansi(true, None));
        assert!(log_ansi(true, Some(OsStr::new(""))));
        assert!(!log_ansi(true, Some(OsStr::new("1"))));
        assert!(!log_ansi(false, None));
    }
}
