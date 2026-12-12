// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Slack Socket Mode client: `apps.connections.open`, validated `wss://*.slack.com`
//! WebSocket connect, envelope `ack` handling, and `events_api` dispatch parsing.

use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};

use crate::error::SlackError;
use crate::rest::{
    build_http_client, read_capped_body, DEFAULT_API_BASE, MAX_RESPONSE_BODY_BYTES,
};

/// Default timeout for opening a Socket Mode WebSocket connection.
pub const DEFAULT_WS_CONNECT_TIMEOUT: Duration = Duration::from_secs(30);

/// Maximum inbound Socket Mode WebSocket message/frame size (4 MiB).
pub const MAX_SOCKET_FRAME_BYTES: usize = 4 * 1024 * 1024;

/// Validate a Slack Socket Mode WebSocket URL returned by `apps.connections.open`:
/// - `wss://` scheme only;
/// - no userinfo (`user:pass@`);
/// - domain host only (no IP literals);
/// - hostname must be a valid `*.slack.com` subdomain (e.g. `wss-primary.slack.com`).
pub fn validate_socket_url(raw: &str) -> Result<url::Url, SlackError> {
    let parsed = url::Url::parse(raw)
        .map_err(|e| SlackError::Config(format!("invalid slack socket URL: {e}")))?;
    if parsed.scheme() != "wss" {
        return Err(SlackError::Config(format!(
            "slack socket URL must use wss:// scheme, got {}",
            parsed.scheme()
        )));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(SlackError::Config(
            "slack socket URL must not contain userinfo".into(),
        ));
    }
    let host = match parsed.host() {
        Some(url::Host::Domain(domain)) => domain.to_ascii_lowercase(),
        Some(url::Host::Ipv4(_) | url::Host::Ipv6(_)) | None => {
            return Err(SlackError::Config(
                "slack socket URL must use a *.slack.com domain, not an IP literal".into(),
            ));
        }
    };
    let allowed = host.strip_suffix(".slack.com").is_some_and(|prefix| {
        !prefix.is_empty()
            && !prefix.starts_with('.')
            && !prefix.ends_with('.')
            && !prefix.contains("..")
    });
    if !allowed {
        return Err(SlackError::Config(format!(
            "slack socket URL host '{host}' is not an allowed *.slack.com host"
        )));
    }
    Ok(parsed)
}

/// Configuration for Slack Socket Mode (`SLACK_APP_TOKEN`).
#[derive(Clone)]
pub struct SocketModeConfig {
    /// App-level token (`xapp-...`) with `connections:write` scope. Never logged.
    pub app_token: String,
    /// Slack Web API base URL used for `apps.connections.open`.
    pub api_base: String,
}

impl std::fmt::Debug for SocketModeConfig {
    /// Redacts `app_token` as `***` so `{:?}` never leaks credentials.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SocketModeConfig")
            .field("app_token", &"***")
            .field("api_base", &self.api_base)
            .finish()
    }
}

impl SocketModeConfig {
    /// Build a config pointed at the real Slack Web API.
    #[must_use]
    pub fn new(app_token: impl Into<String>) -> Self {
        Self {
            app_token: app_token.into(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

/// Call `POST /apps.connections.open` with `cfg.app_token` and validate the
/// returned `wss://*.slack.com` URL.
pub async fn open_connection_url(
    client: &reqwest::Client,
    cfg: &SocketModeConfig,
) -> Result<String, SlackError> {
    if cfg.app_token.is_empty() {
        return Err(SlackError::Config("missing required app_token".into()));
    }
    let url = format!(
        "{}/apps.connections.open",
        cfg.api_base.trim_end_matches('/')
    );
    let response = client
        .post(&url)
        .header("Authorization", format!("Bearer {}", cfg.app_token))
        .send()
        .await
        .map_err(|e| SlackError::Http(e.to_string()))?;

    let status = response.status();
    if status.as_u16() == 429 {
        let retry_after = response
            .headers()
            .get("Retry-After")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("1")
            .to_string();
        return Err(SlackError::RateLimited {
            retry_after_seconds: retry_after,
        });
    }
    if status.as_u16() == 401 || status.as_u16() == 403 {
        return Err(SlackError::AuthRejected(status.as_u16()));
    }
    if status.is_redirection() {
        return Err(SlackError::Http(format!(
            "unexpected redirect HTTP {}",
            status.as_u16()
        )));
    }
    if status.is_client_error() {
        let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES)
            .await
            .unwrap_or_default();
        let body = String::from_utf8_lossy(&raw);
        return Err(SlackError::ClientError {
            status: status.as_u16(),
            body: body.chars().take(200).collect(),
        });
    }
    if status.is_server_error() {
        return Err(SlackError::ServerError(status.as_u16()));
    }

    let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES).await?;
    let body: serde_json::Value =
        serde_json::from_slice(&raw).map_err(|e| SlackError::Decode(e.to_string()))?;
    if body.get("ok").and_then(serde_json::Value::as_bool) != Some(true) {
        let error = body
            .get("error")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("unknown_error")
            .to_string();
        return Err(SlackError::ApiError { error });
    }
    let ws_url = body
        .get("url")
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| SlackError::Decode("apps.connections.open missing url".into()))?;
    let validated = validate_socket_url(ws_url)?;
    Ok(validated.to_string())
}

#[derive(Debug, Deserialize)]
struct RawSocketEnvelope {
    #[serde(default)]
    envelope_id: Option<String>,
    #[serde(rename = "type")]
    envelope_type: String,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    payload: serde_json::Value,
}

/// One parsed inbound Slack Socket Mode `events_api` dispatch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SlackEvent {
    /// The envelope id that was acknowledged on the wire.
    pub envelope_id: String,
    /// Inner `event.type` (e.g. `"message"`, `"app_mention"`).
    pub event_type: String,
    /// Channel id if present on `payload.event.channel`.
    pub channel: Option<String>,
    /// Author user id if present on `payload.event.user`.
    pub user: Option<String>,
    /// Message text if present on `payload.event.text`.
    pub text: Option<String>,
    /// Event timestamp if present on `payload.event.ts`.
    pub ts: Option<String>,
    /// Raw `payload` JSON value for downstream consumers.
    pub payload: serde_json::Value,
}

/// Parse an `events_api` envelope payload into a [`SlackEvent`].
#[must_use]
pub fn parse_events_api_payload(
    envelope_id: String,
    payload: serde_json::Value,
) -> Option<SlackEvent> {
    let event = payload.get("event")?;
    let event_type = event.get("type")?.as_str()?.to_string();
    let channel = event
        .get("channel")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let user = event
        .get("user")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let text = event
        .get("text")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let ts = event
        .get("ts")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    Some(SlackEvent {
        envelope_id,
        event_type,
        channel,
        user,
        text,
        ts,
        payload,
    })
}

/// One connected Slack Socket Mode session, generic over the underlying stream
/// so tests can drive it over an in-memory `tokio::io::duplex` pipe.
pub struct SocketSession<S> {
    ws: WebSocketStream<S>,
}

impl<S> std::fmt::Debug for SocketSession<S> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SocketSession").finish_non_exhaustive()
    }
}

impl<S> SocketSession<S>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    /// Wrap an already-upgraded WebSocket stream as a [`SocketSession`].
    #[must_use]
    pub fn from_stream(ws: WebSocketStream<S>) -> Self {
        Self { ws }
    }

    /// Read frames until the next `events_api` dispatch is received, the server
    /// requests a `disconnect`, or the stream closes (`Ok(None)`).
    ///
    /// Automatically acknowledges every envelope carrying an `envelope_id`
    /// with `{"envelope_id":"..."}` as required by Slack Socket Mode.
    pub async fn next_event(&mut self) -> Result<Option<SlackEvent>, SlackError> {
        loop {
            let Some(frame_res) = self.ws.next().await else {
                return Ok(None);
            };
            let frame = frame_res.map_err(|e| SlackError::Transport(e.to_string()))?;
            let text = match frame {
                Message::Text(text) => text.to_string(),
                Message::Ping(payload) => {
                    self.ws
                        .send(Message::Pong(payload))
                        .await
                        .map_err(|e| SlackError::Transport(e.to_string()))?;
                    continue;
                }
                Message::Close(_) => return Ok(None),
                _ => continue,
            };

            let envelope: RawSocketEnvelope =
                serde_json::from_str(&text).map_err(|e| SlackError::Decode(e.to_string()))?;
            tracing::debug!(
                envelope_type = %envelope.envelope_type,
                has_envelope_id = envelope.envelope_id.is_some(),
                "slack socket mode frame received"
            );

            if let Some(ref envelope_id) = envelope.envelope_id {
                let ack = serde_json::json!({ "envelope_id": envelope_id }).to_string();
                self.ws
                    .send(Message::text(ack))
                    .await
                    .map_err(|e| SlackError::Transport(e.to_string()))?;
            }

            match envelope.envelope_type.as_str() {
                "hello" => continue,
                "disconnect" => {
                    return Err(SlackError::DisconnectRequested {
                        reason: envelope.reason.unwrap_or_else(|| "unknown".to_string()),
                    });
                }
                "events_api" => {
                    let id = envelope.envelope_id.unwrap_or_default();
                    if let Some(event) = parse_events_api_payload(id, envelope.payload) {
                        return Ok(Some(event));
                    }
                }
                _ => {}
            }
        }
    }
}

fn socket_ws_config() -> WebSocketConfig {
    WebSocketConfig::default()
        .max_message_size(Some(MAX_SOCKET_FRAME_BYTES))
        .max_frame_size(Some(MAX_SOCKET_FRAME_BYTES))
}

/// Connect to a validated Slack Socket Mode WebSocket URL with bounded frames
/// and a connect timeout.
pub async fn connect_socket(
    ws_url: &str,
) -> Result<SocketSession<MaybeTlsStream<tokio::net::TcpStream>>, SlackError> {
    let validated = validate_socket_url(ws_url)?;
    let (ws, _response) = tokio::time::timeout(
        DEFAULT_WS_CONNECT_TIMEOUT,
        tokio_tungstenite::connect_async_with_config(
            validated.as_str(),
            Some(socket_ws_config()),
            false,
        ),
    )
    .await
    .map_err(|_| SlackError::Transport("timed out connecting to slack socket mode".into()))?
    .map_err(|e| SlackError::Transport(e.to_string()))?;
    Ok(SocketSession::from_stream(ws))
}

/// Receiver: negotiates a fresh Socket Mode URL via `apps.connections.open`
/// and connects over TLS with bounded frames.
pub struct SlackSocketReceiver {
    client: reqwest::Client,
    config: SocketModeConfig,
}

impl SlackSocketReceiver {
    /// Build a receiver with a hardened HTTP client. Does not connect yet.
    #[must_use]
    pub fn new(config: SocketModeConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self { client, config }
    }

    /// Call `apps.connections.open` and connect to the returned `wss://*.slack.com` URL.
    pub async fn connect(
        &self,
    ) -> Result<SocketSession<MaybeTlsStream<tokio::net::TcpStream>>, SlackError> {
        let ws_url = open_connection_url(&self.client, &self.config).await?;
        connect_socket(&ws_url).await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use tokio_tungstenite::tungstenite::protocol::Role;
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    #[test]
    fn validate_socket_url_allows_slack_wss_subdomains() {
        for ok in [
            "wss://wss-primary.slack.com/link/?ticket=abc",
            "wss://wss-backup.slack.com/link/?ticket=xyz",
            "wss://WSS-PRIMARY.SLACK.COM/link/",
        ] {
            assert!(validate_socket_url(ok).is_ok(), "{ok}");
        }
    }

    #[test]
    fn validate_socket_url_rejects_unsafe_urls() {
        for bad in [
            "not-a-url",
            "ws://wss-primary.slack.com/link",
            "https://wss-primary.slack.com/link",
            "wss://slack.com/link",
            "wss://evil.example/link",
            "wss://wss-primary.slack.com.evil.example/link",
            "wss://user:pass@wss-primary.slack.com/link",
            "wss://127.0.0.1/link",
            "wss://[::1]/link",
            "wss://.slack.com/link",
        ] {
            assert!(
                matches!(validate_socket_url(bad), Err(SlackError::Config(_))),
                "expected Config error for {bad:?}"
            );
        }
    }

    #[test]
    fn socket_mode_config_debug_redacts_app_token() {
        let cfg = SocketModeConfig::new("xapp-1-SUPERSECRET-999");
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("SUPERSECRET"));
        assert!(dbg.contains("***"));
        assert!(dbg.contains(DEFAULT_API_BASE));
    }

    #[tokio::test]
    async fn open_connection_url_returns_validated_wss_url() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/apps.connections.open"))
            .and(header("Authorization", "Bearer xapp-test-token"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "ok": true,
                "url": "wss://wss-primary.slack.com/link/?ticket=t123"
            })))
            .mount(&server)
            .await;

        let cfg = SocketModeConfig {
            app_token: "xapp-test-token".to_string(),
            api_base: server.uri(),
        };
        let client = build_http_client().expect("client");
        let url = open_connection_url(&client, &cfg).await.expect("open ok");
        assert_eq!(url, "wss://wss-primary.slack.com/link/?ticket=t123");
    }

    #[tokio::test]
    async fn open_connection_url_rejects_untrusted_host_from_server() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/apps.connections.open"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "ok": true,
                "url": "wss://evil.example/link"
            })))
            .mount(&server)
            .await;

        let cfg = SocketModeConfig {
            app_token: "xapp-test-token".to_string(),
            api_base: server.uri(),
        };
        let client = build_http_client().expect("client");
        let err = open_connection_url(&client, &cfg)
            .await
            .expect_err("untrusted host must fail");
        assert!(matches!(err, SlackError::Config(_)));
    }

    #[tokio::test]
    async fn open_connection_url_handles_ok_false_and_empty_token() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/apps.connections.open"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "ok": false,
                "error": "invalid_auth"
            })))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let cfg = SocketModeConfig {
            app_token: "xapp-test".to_string(),
            api_base: server.uri(),
        };
        assert!(matches!(
            open_connection_url(&client, &cfg).await,
            Err(SlackError::ApiError { error }) if error == "invalid_auth"
        ));

        let empty_cfg = SocketModeConfig {
            app_token: String::new(),
            api_base: server.uri(),
        };
        assert!(matches!(
            open_connection_url(&client, &empty_cfg).await,
            Err(SlackError::Config(_))
        ));
    }

    #[tokio::test]
    async fn socket_session_acks_events_api_and_handles_disconnect() {
        let (client_io, server_io) = tokio::io::duplex(16384);
        let mut server_ws =
            tokio_tungstenite::WebSocketStream::from_raw_socket(server_io, Role::Server, None)
                .await;
        let client_ws =
            tokio_tungstenite::WebSocketStream::from_raw_socket(client_io, Role::Client, None)
                .await;

        let server_task = tokio::spawn(async move {
            server_ws
                .send(Message::text(r#"{"type":"hello","num_connections":1}"#))
                .await
                .expect("send hello");
            server_ws
                .send(Message::text(
                    r#"{"envelope_id":"env-42","type":"events_api","payload":{"event":{"type":"message","channel":"C123","user":"U99","text":"hello slack","ts":"1700.1"}}}"#,
                ))
                .await
                .expect("send event");

            let ack_frame = server_ws
                .next()
                .await
                .expect("ack frame")
                .expect("ok frame");
            let ack_json: serde_json::Value =
                serde_json::from_str(&ack_frame.into_text().expect("text")).expect("json");
            assert_eq!(ack_json["envelope_id"], "env-42");

            server_ws
                .send(Message::text(
                    r#"{"type":"disconnect","reason":"refresh_requested"}"#,
                ))
                .await
                .expect("send disconnect");
        });

        let mut session = SocketSession::from_stream(client_ws);
        let dbg = format!("{session:?}");
        assert!(dbg.contains("SocketSession"));

        let ev = session
            .next_event()
            .await
            .expect("ok")
            .expect("event present");
        assert_eq!(ev.envelope_id, "env-42");
        assert_eq!(ev.event_type, "message");
        assert_eq!(ev.channel.as_deref(), Some("C123"));
        assert_eq!(ev.user.as_deref(), Some("U99"));
        assert_eq!(ev.text.as_deref(), Some("hello slack"));
        assert_eq!(ev.ts.as_deref(), Some("1700.1"));

        let err = session
            .next_event()
            .await
            .expect_err("disconnect must error");
        assert!(
            matches!(err, SlackError::DisconnectRequested { reason } if reason == "refresh_requested")
        );

        server_task.await.expect("server task");
    }

    #[tokio::test]
    async fn connect_socket_rejects_unsafe_url_before_connecting() {
        let err = connect_socket("ws://evil.example/link")
            .await
            .expect_err("unsafe url");
        assert!(matches!(err, SlackError::Config(_)));
    }
}
