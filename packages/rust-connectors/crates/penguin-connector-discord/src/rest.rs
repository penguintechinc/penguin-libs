// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Discord REST message sender: `POST /channels/{channel_id}/messages`.
//!
//! Ports `core/svc_action/bundles/discord_send_action.py::send_message`'s
//! (the `waddles` repo) status-code interpretation exactly: `429` is
//! retryable (caller owns the actual backoff — this crate never sleeps),
//! `401`/`403` is a non-retryable auth rejection, other `4xx` is
//! non-retryable, `5xx` is retryable. Does **not** apply the Python
//! bundle's SSRF guard (`waddle_transports.url_guard`) — that guard exists
//! because a *bundle* chooses the destination URL for its own egress; this
//! connector's channel/API-base configuration is operator-supplied
//! infrastructure, not bundle-controlled egress (design spec §10.6: "ingest's
//! own outbound connections are infrastructure, not bundle egress").

use std::time::Duration;

use crate::error::DiscordError;
use crate::gateway::DEFAULT_API_BASE;

/// Default TCP/TLS connect timeout for Discord REST requests.
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// Default end-to-end request timeout for Discord REST requests.
pub const DEFAULT_REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Maximum response body bytes read from Discord REST endpoints (256 KiB).
pub const MAX_RESPONSE_BODY_BYTES: usize = 256 * 1024;

/// Validate a Discord snowflake `channel_id`: 17–20 ASCII digits.
pub fn validate_channel_id(channel_id: &str) -> Result<(), DiscordError> {
    if channel_id.is_empty() {
        return Err(DiscordError::Config("missing required channel_id".into()));
    }
    if !(17..=20).contains(&channel_id.len()) || !channel_id.bytes().all(|b| b.is_ascii_digit()) {
        return Err(DiscordError::Config(
            "invalid channel_id: expected 17-20 ASCII digits".into(),
        ));
    }
    Ok(())
}

/// Build a hardened `reqwest::Client` with connect/request timeouts and
/// redirects disabled (`redirect::Policy::none()`).
pub fn build_http_client() -> Result<reqwest::Client, DiscordError> {
    reqwest::Client::builder()
        .connect_timeout(DEFAULT_CONNECT_TIMEOUT)
        .timeout(DEFAULT_REQUEST_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| DiscordError::Config(format!("failed to build HTTP client: {e}")))
}

async fn read_capped_body(
    mut response: reqwest::Response,
    max_bytes: usize,
) -> Result<Vec<u8>, DiscordError> {
    let mut buf = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|e| DiscordError::Http(e.to_string()))?
    {
        let remaining = max_bytes.saturating_sub(buf.len());
        if remaining == 0 {
            break;
        }
        let take = chunk.len().min(remaining);
        buf.extend_from_slice(&chunk[..take]);
        if buf.len() >= max_bytes {
            break;
        }
    }
    Ok(buf)
}

/// Discord REST sender configuration.
#[derive(Clone)]
pub struct DiscordConfig {
    /// The bot token, sent as `Authorization: Bot <token>`. Never logged.
    pub bot_token: String,
    /// The Discord REST API base URL.
    pub api_base: String,
}

impl std::fmt::Debug for DiscordConfig {
    /// Formats `api_base` and replaces `bot_token` with `***`, so a `{:?}`
    /// in a log or panic message cannot leak the bot credential.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("DiscordConfig")
            .field("bot_token", &"***")
            .field("api_base", &self.api_base)
            .finish()
    }
}

impl DiscordConfig {
    /// Build a config pointed at the real Discord API.
    #[must_use]
    pub fn new(bot_token: impl Into<String>) -> Self {
        Self {
            bot_token: bot_token.into(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

/// The outcome of a successful send.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SendResult {
    /// The HTTP status Discord returned (always a `2xx` on this variant).
    pub http_status: u16,
    /// The created message's snowflake id, when Discord's response body
    /// parsed cleanly — best-effort, never fatal if absent.
    pub message_id: Option<String>,
}

/// Send one chat message to `channel_id`.
pub async fn send_message(
    client: &reqwest::Client,
    cfg: &DiscordConfig,
    channel_id: &str,
    text: &str,
) -> Result<SendResult, DiscordError> {
    validate_channel_id(channel_id)?;
    if text.is_empty() {
        return Err(DiscordError::Config("missing required text".into()));
    }

    let url = format!(
        "{}/channels/{channel_id}/messages",
        cfg.api_base.trim_end_matches('/')
    );
    let response = client
        .post(&url)
        .header("Authorization", format!("Bot {}", cfg.bot_token))
        .json(&serde_json::json!({"content": text}))
        .send()
        .await
        .map_err(|e| DiscordError::Http(e.to_string()))?;

    let status = response.status();
    if status.as_u16() == 429 {
        let retry_after = response
            .headers()
            .get("Retry-After")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("1")
            .to_string();
        return Err(DiscordError::RateLimited {
            retry_after_seconds: retry_after,
        });
    }
    if status.as_u16() == 401 || status.as_u16() == 403 {
        return Err(DiscordError::AuthRejected(status.as_u16()));
    }
    if status.is_redirection() {
        return Err(DiscordError::Http(format!(
            "unexpected redirect HTTP {}",
            status.as_u16()
        )));
    }
    if status.is_client_error() {
        let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES)
            .await
            .unwrap_or_default();
        let body = String::from_utf8_lossy(&raw);
        return Err(DiscordError::ClientError {
            status: status.as_u16(),
            body: body.chars().take(200).collect(),
        });
    }
    if status.is_server_error() {
        return Err(DiscordError::ServerError(status.as_u16()));
    }

    let http_status = status.as_u16();
    let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES).await?;
    let message_id = serde_json::from_slice::<serde_json::Value>(&raw)
        .ok()
        .and_then(|body| {
            body.get("id")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string)
        });

    Ok(SendResult {
        http_status,
        message_id,
    })
}

/// Sender: a thin wrapper pairing a hardened `reqwest::Client` with
/// [`DiscordConfig`].
pub struct DiscordRestSender {
    client: reqwest::Client,
    config: DiscordConfig,
}

impl DiscordRestSender {
    /// Build a sender with a hardened `reqwest::Client` (timeouts + no
    /// redirects) for the given config.
    #[must_use]
    pub fn new(config: DiscordConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self { client, config }
    }

    /// Fallible constructor returning any HTTP client build error.
    pub fn try_new(config: DiscordConfig) -> Result<Self, DiscordError> {
        let client = build_http_client()?;
        Ok(Self { client, config })
    }

    /// Send one chat message to `channel_id`.
    pub async fn send(&self, channel_id: &str, text: &str) -> Result<SendResult, DiscordError> {
        send_message(&self.client, &self.config, channel_id, text).await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    const CHANNEL_ID: &str = "123456789012345678";

    fn cfg_for(server: &MockServer) -> DiscordConfig {
        DiscordConfig {
            bot_token: "tok".to_string(),
            api_base: server.uri(),
        }
    }

    #[test]
    fn validate_channel_id_accepts_17_to_20_digits() {
        assert!(validate_channel_id("12345678901234567").is_ok());
        assert!(validate_channel_id("123456789012345678").is_ok());
        assert!(validate_channel_id("12345678901234567890").is_ok());
    }

    #[test]
    fn validate_channel_id_rejects_malformed_values() {
        for bad in [
            "",
            "6",
            "1234567890123456",
            "123456789012345678901",
            "12345678901234567a",
            "../guilds/12345678",
            "12345678901234567 ",
        ] {
            assert!(
                matches!(validate_channel_id(bad), Err(DiscordError::Config(_))),
                "expected Config error for {bad:?}"
            );
        }
    }

    #[tokio::test]
    async fn send_message_success_parses_id() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .and(header("Authorization", "Bot tok"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"id": "42"})))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let result = send_message(&client, &cfg_for(&server), CHANNEL_ID, "hi")
            .await
            .expect("should succeed");
        assert_eq!(result.http_status, 200);
        assert_eq!(result.message_id, Some("42".to_string()));
    }

    #[tokio::test]
    async fn send_message_rate_limited_is_retryable() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(429).insert_header("Retry-After", "3"))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), CHANNEL_ID, "hi")
            .await
            .expect_err("should fail");
        assert!(err.is_retryable());
        assert!(
            matches!(err, DiscordError::RateLimited { retry_after_seconds } if retry_after_seconds == "3")
        );
    }

    #[tokio::test]
    async fn send_message_auth_rejected_is_not_retryable() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(401))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), CHANNEL_ID, "hi")
            .await
            .expect_err("should fail");
        assert!(!err.is_retryable());
        assert!(matches!(err, DiscordError::AuthRejected(401)));
    }

    #[tokio::test]
    async fn send_message_does_not_follow_redirects() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(
                ResponseTemplate::new(302).insert_header("Location", "https://evil.example/steal"),
            )
            .mount(&server)
            .await;

        let sender = DiscordRestSender::try_new(cfg_for(&server)).expect("sender");
        let err = sender
            .send(CHANNEL_ID, "hi")
            .await
            .expect_err("redirect must not be followed");
        assert!(matches!(err, DiscordError::Http(_)));
    }

    #[tokio::test]
    async fn send_message_caps_oversized_response_body() {
        let server = MockServer::start().await;
        let huge = "x".repeat(MAX_RESPONSE_BODY_BYTES + 4096);
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(200).set_body_string(huge))
            .mount(&server)
            .await;

        let sender = DiscordRestSender::new(cfg_for(&server));
        let res = sender
            .send(CHANNEL_ID, "hi")
            .await
            .expect("capped non-json body still succeeds with None id");
        assert_eq!(res.http_status, 200);
        assert_eq!(res.message_id, None);
    }

    #[tokio::test]
    async fn send_message_client_error_is_not_retryable() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(400).set_body_string("bad request"))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), CHANNEL_ID, "hi")
            .await
            .expect_err("should fail");
        assert!(!err.is_retryable());
        assert!(matches!(err, DiscordError::ClientError { status: 400, .. }));
    }

    #[tokio::test]
    async fn send_message_server_error_is_retryable() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(503))
            .mount(&server)
            .await;

        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), CHANNEL_ID, "hi")
            .await
            .expect_err("should fail");
        assert!(err.is_retryable());
        assert!(matches!(err, DiscordError::ServerError(503)));
    }

    #[tokio::test]
    async fn send_message_rejects_empty_channel_id() {
        let server = MockServer::start().await;
        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), "", "hi")
            .await
            .expect_err("should fail");
        assert!(matches!(err, DiscordError::Config(_)));
    }

    #[tokio::test]
    async fn send_message_rejects_empty_text() {
        let server = MockServer::start().await;
        let client = build_http_client().expect("client");
        let err = send_message(&client, &cfg_for(&server), CHANNEL_ID, "")
            .await
            .expect_err("should fail");
        assert!(matches!(err, DiscordError::Config(_)));
    }

    #[tokio::test]
    async fn rest_sender_wrapper_delegates() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path(format!("/channels/{CHANNEL_ID}/messages")))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({"id": "1"})))
            .mount(&server)
            .await;

        let sender = DiscordRestSender::new(cfg_for(&server));
        let result = sender.send(CHANNEL_ID, "hi").await.expect("should succeed");
        assert_eq!(result.message_id, Some("1".to_string()));
    }

    #[test]
    fn config_new_points_at_the_real_discord_api() {
        let cfg = DiscordConfig::new("tok");
        assert_eq!(cfg.bot_token, "tok");
        assert_eq!(cfg.api_base, crate::gateway::DEFAULT_API_BASE);
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod secret_redaction_tests {
    use super::*;

    /// Regression: `{:?}` on a config must never print the bot token (S-02).
    #[test]
    fn discord_config_debug_redacts_bot_token() {
        let cfg = DiscordConfig::new("MTIzNDU2.SECRETTOKENVALUE.wXyZ9");
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("SECRETTOKENVALUE"), "token leaked: {dbg}");
        assert!(!dbg.contains("wXyZ9"), "token suffix leaked: {dbg}");
        assert!(dbg.contains("***"), "redaction marker missing: {dbg}");
        assert!(
            dbg.contains(DEFAULT_API_BASE),
            "non-secret field missing: {dbg}"
        );
    }
}
