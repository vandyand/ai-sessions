//! codex-cloud: drive Codex cloud conversations without the TUI. Every command prints one JSON line.
//!
//! Sign-in uses Codex's own AuthManager on the normal CODEX_HOME, so token refresh behaves exactly
//! as in the `codex` CLI. Tokens are never printed.
//!
//!   codex-cloud envs
//!   codex-cloud start --env ENV_ID --message-id ID --text-file PATH [--model M]
//!   codex-cloud send  --thread ID --message-id ID --text-file PATH [--mode start|steer|queue]
//!   codex-cloud turns --thread ID [--limit N]
//!   codex-cloud items --thread ID [--turn ID] [--limit N]
//!   codex-cloud interrupt --thread ID --turn ID
//!   codex-cloud api --method GET|POST|PATCH --path /v1/environment-configs[...] [--body-file PATH]
//!     (environment-config endpoints only; prints status and the JSON body, never credentials)

use anyhow::{Context, Result, anyhow, bail};
use codex_cloud_client as cloud;
use codex_http_client::{HttpClientFactory, OutboundProxyPolicy};
use codex_login::{AuthCredentialsStoreMode, AuthKeyringBackendKind, AuthManager, AuthRouteConfig};
use serde_json::{Value, json};
use std::collections::HashMap;

const ORIGIN: &str = "https://codex-cloud-backend.chatgpt.com";

fn flags(args: &[String]) -> Result<HashMap<String, String>> {
    let mut out = HashMap::new();
    let mut it = args.iter();
    while let Some(key) = it.next() {
        let name = key.strip_prefix("--").ok_or_else(|| anyhow!("unexpected argument {key}"))?;
        let value = it.next().ok_or_else(|| anyhow!("--{name} needs a value"))?;
        out.insert(name.to_owned(), value.clone());
    }
    Ok(out)
}

fn need<'a>(f: &'a HashMap<String, String>, key: &str) -> Result<&'a str> {
    f.get(key).map(String::as_str).ok_or_else(|| anyhow!("--{key} is required"))
}

async fn token_and_account() -> Result<(HttpClientFactory, String, String)> {
    let factory = HttpClientFactory::new(OutboundProxyPolicy::RespectSystemProxy);
    let home = codex_utils_home_dir::find_codex_home()?.to_path_buf();
    let manager = AuthManager::shared(
        home,
        /*enable_codex_api_key_env*/ false,
        AuthCredentialsStoreMode::default(),
        None,
        None,
        AuthKeyringBackendKind::default(),
        AuthRouteConfig::from_http_client_factory(factory.clone()),
    )
    .await;
    let auth = manager.auth().await.ok_or_else(|| anyhow!("Codex is not signed in; run `codex login`"))?;
    if !auth.is_chatgpt_auth() {
        bail!("Codex cloud needs ChatGPT sign-in, not an API key");
    }
    let account = auth.get_account_id().ok_or_else(|| anyhow!("no ChatGPT account selected"))?;
    let token = auth.get_token().context("reading the Codex access token")?;
    Ok((factory, token, account))
}

async fn api(f: &HashMap<String, String>) -> Result<Value> {
    let path = need(f, "path")?;
    if !path.starts_with("/v1/environment-configs") || path.contains("..") {
        bail!("api is limited to /v1/environment-configs paths");
    }
    let method = http::Method::from_bytes(f.get("method").map(String::as_str).unwrap_or("GET").as_bytes())
        .map_err(|_| anyhow!("bad --method"))?;
    let (_factory, token, account) = token_and_account().await?;
    let http = codex_http_client::HttpClientBuilder::new()
        .without_redirects()
        .without_request_logging()
        .build_direct()
        .map_err(|e| anyhow!("http client: {e}"))?;
    let mut req = http
        .request(method, format!("{ORIGIN}{path}"))
        .header("authorization", format!("Bearer {token}"))
        .header(codex_http_client::CHATGPT_ACCOUNT_ID_HEADER, account)
        .header("x-openai-product-sku", "codex");
    if let Some(file) = f.get("body-file") {
        let body = std::fs::read_to_string(file).with_context(|| format!("reading {file}"))?;
        let _: Value = serde_json::from_str(&body).context("--body-file must be JSON")?;
        req = req.header("content-type", "application/json").body(body);
    }
    let resp = req.send().await.map_err(|e| anyhow!("request failed: {e}"))?;
    let status = match resp.error_for_status_ref() {
        Ok(_) => "ok".to_owned(),
        Err(e) => format!("{e}"),
    };
    let text = resp.text().await.map_err(|e| anyhow!("reading body: {e}"))?;
    let body: Value = serde_json::from_str(&text).unwrap_or(Value::String(text.chars().take(2000).collect()));
    Ok(json!({ "status": status, "body": body }))
}

async fn client() -> Result<cloud::Client> {
    let factory = HttpClientFactory::new(OutboundProxyPolicy::RespectSystemProxy);
    let home = codex_utils_home_dir::find_codex_home()?.to_path_buf();
    let manager = AuthManager::shared(
        home,
        /*enable_codex_api_key_env*/ false,
        AuthCredentialsStoreMode::default(),
        None,
        None,
        AuthKeyringBackendKind::default(),
        AuthRouteConfig::from_http_client_factory(factory.clone()),
    )
    .await;
    let auth = manager.auth().await.ok_or_else(|| anyhow!("Codex is not signed in; run `codex login`"))?;
    if !auth.is_chatgpt_auth() {
        bail!("Codex cloud needs ChatGPT sign-in, not an API key");
    }
    let account = auth.get_account_id().ok_or_else(|| anyhow!("no ChatGPT account selected"))?;
    let token = auth.get_token().context("reading the Codex access token")?;
    let credentials = cloud::Credentials::new(&token, &account).map_err(|e| anyhow!("{e}"))?;
    cloud::Client::new(&factory, ORIGIN, credentials).map_err(|e| anyhow!("{e}"))
}

fn text_input(f: &HashMap<String, String>) -> Result<Vec<cloud::UserMessageInput>> {
    let text = std::fs::read_to_string(need(f, "text-file")?).context("reading --text-file")?;
    Ok(vec![cloud::UserMessageInput::Text { text, text_elements: vec![] }])
}

fn mode(name: Option<&String>) -> Result<cloud::SubmissionMode> {
    Ok(match name.map(String::as_str).unwrap_or("start") {
        "start" => cloud::SubmissionMode::StartIfIdle,
        "steer" => cloud::SubmissionMode::Steer,
        "queue" => cloud::SubmissionMode::Queue,
        other => bail!("unknown --mode {other}"),
    })
}

fn turn_json(t: &cloud::TurnSummary) -> Value {
    json!({
        "id": t.id,
        "status": format!("{:?}", t.status),
        "started_at": t.started_at,
        "completed_at": t.completed_at,
        "duration_ms": t.duration_ms,
        "error": t.error.as_ref().map(|e| e.message.clone()),
    })
}

fn admission_json(a: &cloud::Admission) -> Value {
    let (outcome, turn) = match &a.outcome {
        cloud::AdmissionOutcome::Started(t) => ("started", Some(turn_json(t))),
        cloud::AdmissionOutcome::Steered(t) => ("steered", Some(turn_json(t))),
        cloud::AdmissionOutcome::Duplicate { turn_id } => ("duplicate", Some(json!({ "id": turn_id }))),
        cloud::AdmissionOutcome::Queued { submission_id } => ("queued", Some(json!({ "submission_id": submission_id }))),
    };
    json!({ "thread_id": a.thread_id, "message_id": a.client_user_message_id, "outcome": outcome, "turn": turn })
}

fn item_json(item: &cloud::HistoryItem) -> Value {
    let summary = match &item.summary {
        None => json!({ "kind": "other" }),
        Some(cloud::ItemSummary::UserMessage { content, .. }) => {
            let text: Vec<String> = content
                .iter()
                .filter_map(|c| match c {
                    cloud::UserMessageInput::Text { text, .. } => Some(text.clone()),
                    _ => None,
                })
                .collect();
            json!({ "kind": "user", "text": text.join("\n") })
        }
        Some(cloud::ItemSummary::AgentMessage { text, phase, questions, .. }) => json!({
            "kind": "agent",
            "phase": phase.map(|p| format!("{p:?}")),
            "text": text,
            "questions": questions.as_ref().map(|qs| qs.iter().map(|q| json!({ "title": q.title, "options": q.options })).collect::<Vec<_>>()),
        }),
        Some(cloud::ItemSummary::Reasoning { summary, .. }) => json!({ "kind": "reasoning", "text": summary.join("\n") }),
        Some(cloud::ItemSummary::CommandExecution(c)) => json!({
            "kind": "command",
            "command": c.command,
            "exit_code": c.exit_code,
            "output_tail": c.aggregated_output.as_ref().map(|o| o.chars().rev().take(600).collect::<String>().chars().rev().collect::<String>()),
        }),
        Some(cloud::ItemSummary::FileChange { changes, .. }) => json!({
            "kind": "files",
            "paths": changes.iter().map(|c| c.path.clone()).collect::<Vec<_>>(),
        }),
    };
    json!({ "turn_id": item.turn_id, "started_at_ms": item.started_at_ms, "completed_at_ms": item.completed_at_ms, "item": summary })
}

fn page(f: &HashMap<String, String>, default_limit: u32) -> Result<cloud::HistoryQuery> {
    let limit = match f.get("limit") {
        Some(v) => v.parse().context("--limit")?,
        None => default_limit,
    };
    Ok(cloud::HistoryQuery {
        cursor: None,
        limit: Some(limit),
        order: cloud::HistoryOrder::Descending,
        access: cloud::HistoryAccess::Default,
    })
}

async fn run(command: &str, f: HashMap<String, String>) -> Result<Value> {
    if command == "api" {
        return api(&f).await;
    }
    let c = client().await?;
    match command {
        "envs" => {
            let envs = c.list_saved_environments().await.map_err(|e| anyhow!("{e}"))?;
            Ok(json!({ "environments": envs.iter().map(|e| json!({ "id": e.id, "name": e.name })).collect::<Vec<_>>() }))
        }
        "start" => {
            let input = text_input(&f)?;
            let activation = c
                .prewarm_thread(f.get("model").cloned(), None, Some(cloud::EnvironmentSelection::Saved(need(&f, "env")?.to_owned())))
                .await
                .map_err(|e| anyhow!("prewarm: {e}"))?;
            let thread_id = activation.thread.id.clone();
            let admission = c
                .add_user_message(&cloud::AddUserMessageRequest {
                    thread_id: thread_id.clone(),
                    client_user_message_id: need(&f, "message-id")?.to_owned(),
                    input,
                    turn_trigger: None,
                    model: None,
                    effort: None,
                    service_tier: None,
                    mode: cloud::SubmissionMode::StartIfIdle,
                    shared_access: false,
                })
                .await
                .map_err(|e| anyhow!("thread {thread_id} prepared but first message failed (do not resend blindly): {e}"))?;
            Ok(json!({ "thread_id": thread_id, "model": activation.model, "admission": admission_json(&admission) }))
        }
        "send" => {
            let admission = c
                .add_user_message(&cloud::AddUserMessageRequest {
                    thread_id: need(&f, "thread")?.to_owned(),
                    client_user_message_id: need(&f, "message-id")?.to_owned(),
                    input: text_input(&f)?,
                    turn_trigger: None,
                    model: None,
                    effort: None,
                    service_tier: None,
                    mode: mode(f.get("mode"))?,
                    shared_access: false,
                })
                .await
                .map_err(|e| anyhow!("{e}"))?;
            Ok(admission_json(&admission))
        }
        "turns" => {
            let p = c
                .list_turns(&cloud::ListTurnsRequest { thread_id: need(&f, "thread")?.to_owned(), page: page(&f, 10)? })
                .await
                .map_err(|e| anyhow!("{e}"))?;
            Ok(json!({ "turns": p.data.iter().map(|t| turn_json(&t.summary)).collect::<Vec<_>>() }))
        }
        "items" => {
            let p = c
                .list_items(&cloud::ListItemsRequest {
                    thread_id: need(&f, "thread")?.to_owned(),
                    turn_id: f.get("turn").cloned(),
                    page: page(&f, 40)?,
                })
                .await
                .map_err(|e| anyhow!("{e}"))?;
            Ok(json!({ "items": p.data.iter().map(item_json).collect::<Vec<_>>() }))
        }
        "interrupt" => {
            c.interrupt_turn(&cloud::InterruptTurnRequest {
                thread_id: need(&f, "thread")?.to_owned(),
                turn_id: need(&f, "turn")?.to_owned(),
                shared_access: false,
            })
            .await
            .map_err(|e| anyhow!("{e}"))?;
            Ok(json!({ "interrupted": true }))
        }
        other => bail!("unknown command {other}"),
    }
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let result = match args.split_first() {
        Some((command, rest)) => match flags(rest) {
            Ok(f) => run(command, f).await,
            Err(e) => Err(e),
        },
        None => Err(anyhow!("usage: codex-cloud envs|start|send|turns|items|interrupt ...")),
    };
    match result {
        Ok(value) => println!("{}", json!({ "ok": true, "result": value })),
        Err(e) => {
            println!("{}", json!({ "ok": false, "error": format!("{e:#}") }));
            std::process::exit(1);
        }
    }
}
