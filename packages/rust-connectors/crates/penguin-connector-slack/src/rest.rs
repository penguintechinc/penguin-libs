// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Slack REST message sender: `POST /chat.postMessage`.

use std::time::Duration;

use crate::error::SlackError;

/// Default Slack Web API base URL.
pub const DEFAULT_API_BASE: &str = "https://slack.com/api";

/// Default TCP/TLS connect timeout for Slack HTTP requests.
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// Default end-to-end request timeout for Slack HTTP requests.
pub const DEFAULT_REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Maximum response body bytes read from Slack HTTP endpoints (256 KiB).
pub const MAX_RESPONSE_BODY_BYTES: usize = 256 * 1024;

/// Validate a Slack channel id (`C...`, `D...`, `G...`, etc.): 1–64 ASCII
/// alphanumeric, `-`, or `_` characters.
pub fn validate_channel_id(channel: &str) -> Result<(), SlackError> {
    if channel.is_empty() {
        return Err(SlackError::Config("missing required channel".into()));
    }
    if channel.len() > 64
        || !channel
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err(SlackError::Config(
            "invalid slack channel id: expected 1-64 ASCII alphanumeric/dash/underscore chars"
                .into(),
        ));
    }
    Ok(())
}

/// Build a hardened `reqwest::Client` with connect/request timeouts and
/// redirects disabled (`redirect::Policy::none()`).
pub fn build_http_client() -> Result<reqwest::Client, SlackError> {
    reqwest::Client::builder()
        .connect_timeout(DEFAULT_CONNECT_TIMEOUT)
        .timeout(DEFAULT_REQUEST_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| SlackError::Config(format!("failed to build HTTP client: {e}")))
}

pub(crate) async fn read_capped_body(
    mut response: reqwest::Response,
    max_bytes: usize,
) -> Result<Vec<u8>, SlackError> {
    let mut buf = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|e| SlackError::Http(e.to_string()))?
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

/// Configuration for [`SlackRestSender`] (`SLACK_BOT_TOKEN`).
#[derive(Clone)]
pub struct SlackRestConfig {
    /// Bot OAuth token (`xoxb-...`), sent as `Authorization: Bearer <token>`. Never logged.
    pub bot_token: String,
    /// Slack Web API base URL (defaults to [`DEFAULT_API_BASE`]).
    pub api_base: String,
}

impl std::fmt::Debug for SlackRestConfig {
    /// Redacts `bot_token` as `***` so `{:?}` never leaks credentials.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SlackRestConfig")
            .field("bot_token", &"***")
            .field("api_base", &self.api_base)
            .finish()
    }
}

impl SlackRestConfig {
    /// Build a config pointed at the real Slack Web API.
    #[must_use]
    pub fn new(bot_token: impl Into<String>) -> Self {
        Self {
            bot_token: bot_token.into(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

/// Outcome of a successful `chat.postMessage` call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SendResult {
    /// HTTP status returned by Slack (always `2xx`).
    pub http_status: u16,
    /// Channel id echoed by Slack, if present.
    pub channel: Option<String>,
    /// Message timestamp (`ts`), Slack's unique message identifier.
    pub ts: Option<String>,
}

/// Send one chat message via Slack `chat.postMessage`.
pub async fn send_message(
    client: &reqwest::Client,
    cfg: &SlackRestConfig,
    channel: &str,
    text: &str,
) -> Result<SendResult, SlackError> {
    if cfg.bot_token.is_empty() {
        return Err(SlackError::Config("missing required bot_token".into()));
    }
    validate_channel_id(channel)?;
    if text.is_empty() {
        return Err(SlackError::Config("missing required text".into()));
    }

    let url = format!("{}/chat.postMessage", cfg.api_base.trim_end_matches('/'));
    let response = client
        .post(&url)
        .header("Authorization", format!("Bearer {}", cfg.bot_token))
        .json(&serde_json::json!({
            "channel": channel,
            "text": text,
        }))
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

    let http_status = status.as_u16();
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

    Ok(SendResult {
        http_status,
        channel: body
            .get("channel")
            .and_then(serde_json::Value::as_str)
            .map(str::to_string),
        ts: body
            .get("ts")
            .and_then(serde_json::Value::as_str)
            .map(str::to_string),
    })
}

/// Sender pairing a hardened `reqwest::Client` with [`SlackRestConfig`].
pub struct SlackRestSender {
    client: reqwest::Client,
    config: SlackRestConfig,
}

impl SlackRestSender {
    /// Build a sender with a hardened `reqwest::Client` (timeouts + no redirects).
    #[must_use]
    pub fn new(config: SlackRestConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self { client, config }
    }

    /// Fallible constructor returning any HTTP client build error.
    pub fn try_new(config: SlackRestConfig) -> Result<Self, SlackError> {
        let client = build_http_client()?;
        Ok(Self { client, config })
    }

    /// Send one chat message to `channel`.
    pub async fn send(&self, channel: &str, text: &str) -> Result<SendResult, SlackError> {
        send_message(&self.client, &self.config, channel, text).await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn cfg_for(server: &MockServer) -> SlackRestConfig {
        SlackRestConfig {
            bot_token: "xoxb-secret-token".to_string(),
            api_base: server.uri(),
        }
    }

    #[test]
    fn validate_channel_id_accepts_valid_and_rejects_bad() {
        for ok in ["C0123456789", "D999", "G_test-1"] {
            assert!(validate_channel_id(ok).is_ok(), "{ok}");
        }
        let long = "C".repeat(65);
        for bad in ["", "C 123", "../etc", "C123\r\n", long.as_str()] {
            assert!(matches!(
                validate_channel_id(bad),
                Err(SlackError::Config(_))
            ));
        }
    }

    #[test]
    fn rest_config_debug_redacts_bot_token() {
        let cfg = SlackRestConfig::new("xoxb-SUPERSECRET-9999");
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("SUPERSECRET"), "token leaked: {dbg}");
        assert!(dbg.contains("***"));
        assert!(dbg.contains(DEFAULT_API_BASE));
    }

    #[tokio::test]
    async fn send_message_success_parses_ts_and_channel() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .and(header("Authorization", "Bearer xoxb-secret-token"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "ok": true,
                "channel": "C12345",
                "ts": "1700000000.000100"
            })))
            .mount(&server)
            .await;

        let sender = SlackRestSender::try_new(cfg_for(&server)).expect("sender");
        let res = sender.send("C12345", "hello").await.expect("send ok");
        assert_eq!(res.http_status, 200);
        assert_eq!(res.channel.as_deref(), Some("C12345"));
        assert_eq!(res.ts.as_deref(), Some("1700000000.000100"));
    }

    #[tokio::test]
    async fn send_message_ok_false_returns_api_error() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "ok": false,
                "error": "channel_not_found"
            })))
            .mount(&server)
            .await;

        let sender = SlackRestSender::new(cfg_for(&server));
        let err = sender.send("C12345", "hi").await.expect_err("api error");
        assert!(matches!(err, SlackError::ApiError { error } if error == "channel_not_found"));
    }

    #[tokio::test]
    async fn send_message_handles_rate_limit_auth_redirect_client_server_errors() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(ResponseTemplate::new(429).insert_header("Retry-After", "5"))
            .up_to_n_times(1)
            .mount(&server)
            .await;

        let sender = SlackRestSender::new(cfg_for(&server));
        let err = sender.send("C12345", "hi").await.expect_err("429");
        assert!(err.is_retryable());
        assert!(
            matches!(err, SlackError::RateLimited { retry_after_seconds } if retry_after_seconds == "5")
        );

        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(ResponseTemplate::new(401))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        let err = sender.send("C12345", "hi").await.expect_err("401");
        assert!(matches!(err, SlackError::AuthRejected(401)));

        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(
                ResponseTemplate::new(302).insert_header("Location", "https://evil.example"),
            )
            .up_to_n_times(1)
            .mount(&server)
            .await;
        let err = sender.send("C12345", "hi").await.expect_err("302");
        assert!(matches!(err, SlackError::Http(_)));

        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(ResponseTemplate::new(400).set_body_string("bad"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        let err = sender.send("C12345", "hi").await.expect_err("400");
        assert!(matches!(err, SlackError::ClientError { status: 400, .. }));

        Mock::given(method("POST"))
            .and(path("/chat.postMessage"))
            .respond_with(ResponseTemplate::new(502))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        let err = sender.send("C12345", "hi").await.expect_err("502");
        assert!(matches!(err, SlackError::ServerError(502)));
    }

    #[tokio::test]
    async fn send_message_rejects_empty_token_and_empty_text() {
        let server = MockServer::start().await;
        let mut cfg = cfg_for(&server);
        cfg.bot_token.clear();
        let sender = SlackRestSender::new(cfg);
        assert!(matches!(
            sender.send("C12345", "hi").await,
            Err(SlackError::Config(_))
        ));

        let sender2 = SlackRestSender::new(cfg_for(&server));
        assert!(matches!(
            sender2.send("C12345", "").await,
            Err(SlackError::Config(_))
        ));
    }
}
