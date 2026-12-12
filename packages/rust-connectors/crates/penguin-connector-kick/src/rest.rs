// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Kick Public API v1 REST message sender: `POST /public/v1/chat`.

use std::time::Duration;

use crate::error::KickError;

/// Default Kick Public API v1 base URL.
pub const DEFAULT_API_BASE: &str = "https://api.kick.com/public/v1";

/// Default TCP/TLS connect timeout for Kick REST requests.
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// Default end-to-end request timeout for Kick REST requests.
pub const DEFAULT_REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Maximum response body bytes read from Kick REST endpoints (256 KiB).
pub const MAX_RESPONSE_BODY_BYTES: usize = 256 * 1024;

/// Build a hardened `reqwest::Client` with connect/request timeouts and
/// redirects disabled (`redirect::Policy::none()`).
pub fn build_http_client() -> Result<reqwest::Client, KickError> {
    reqwest::Client::builder()
        .connect_timeout(DEFAULT_CONNECT_TIMEOUT)
        .timeout(DEFAULT_REQUEST_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| KickError::Config(format!("failed to build HTTP client: {e}")))
}

async fn read_capped_body(
    mut response: reqwest::Response,
    max_bytes: usize,
) -> Result<Vec<u8>, KickError> {
    let mut buf = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|e| KickError::Http(e.to_string()))?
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

/// Configuration for [`KickRestSender`].
#[derive(Clone)]
pub struct KickRestConfig {
    /// OAuth2 Bearer access token. Never logged.
    pub access_token: String,
    /// Kick API base URL (defaults to [`DEFAULT_API_BASE`]).
    pub api_base: String,
}

impl std::fmt::Debug for KickRestConfig {
    /// Redacts `access_token` as `***` so `{:?}` never leaks credentials.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("KickRestConfig")
            .field("access_token", &"***")
            .field("api_base", &self.api_base)
            .finish()
    }
}

impl KickRestConfig {
    /// Build a config pointed at the real Kick Public API v1.
    #[must_use]
    pub fn new(access_token: impl Into<String>) -> Self {
        Self {
            access_token: access_token.into(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

/// Outcome of a successful Kick chat send.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SendResult {
    /// HTTP status returned by Kick (always `2xx`).
    pub http_status: u16,
    /// Created message id, if present in the response JSON.
    pub message_id: Option<String>,
}

/// Send one chat message via Kick `POST /chat`.
///
/// When `broadcaster_user_id` is `None`, posts with `"type": "bot"` (which
/// Kick routes to the channel attached to the bot token). When `Some(id)`,
/// posts with `"type": "user"` and `"broadcaster_user_id": id`.
pub async fn send_message(
    client: &reqwest::Client,
    cfg: &KickRestConfig,
    broadcaster_user_id: Option<u64>,
    content: &str,
) -> Result<SendResult, KickError> {
    if cfg.access_token.is_empty() {
        return Err(KickError::Config("missing required access_token".into()));
    }
    if content.is_empty() {
        return Err(KickError::Config("missing required content".into()));
    }
    if broadcaster_user_id == Some(0) {
        return Err(KickError::Config(
            "broadcaster_user_id must be non-zero".into(),
        ));
    }

    let payload = match broadcaster_user_id {
        Some(id) => serde_json::json!({
            "type": "user",
            "broadcaster_user_id": id,
            "content": content,
        }),
        None => serde_json::json!({
            "type": "bot",
            "content": content,
        }),
    };

    let url = format!("{}/chat", cfg.api_base.trim_end_matches('/'));
    let response = client
        .post(&url)
        .header("Authorization", format!("Bearer {}", cfg.access_token))
        .json(&payload)
        .send()
        .await
        .map_err(|e| KickError::Http(e.to_string()))?;

    let status = response.status();
    if status.as_u16() == 429 {
        let retry_after = response
            .headers()
            .get("Retry-After")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("1")
            .to_string();
        return Err(KickError::RateLimited {
            retry_after_seconds: retry_after,
        });
    }
    if status.as_u16() == 401 || status.as_u16() == 403 {
        return Err(KickError::AuthRejected(status.as_u16()));
    }
    if status.is_redirection() {
        return Err(KickError::Http(format!(
            "unexpected redirect HTTP {}",
            status.as_u16()
        )));
    }
    if status.is_client_error() {
        let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES)
            .await
            .unwrap_or_default();
        let body = String::from_utf8_lossy(&raw);
        return Err(KickError::ClientError {
            status: status.as_u16(),
            body: body.chars().take(200).collect(),
        });
    }
    if status.is_server_error() {
        return Err(KickError::ServerError(status.as_u16()));
    }

    let http_status = status.as_u16();
    let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES).await?;
    let message_id = serde_json::from_slice::<serde_json::Value>(&raw)
        .ok()
        .and_then(|body| {
            body.get("data")
                .and_then(|d| d.get("message_id"))
                .or_else(|| body.get("message_id"))
                .and_then(serde_json::Value::as_str)
                .map(str::to_string)
        });

    Ok(SendResult {
        http_status,
        message_id,
    })
}

/// Sender pairing a hardened `reqwest::Client` with [`KickRestConfig`].
pub struct KickRestSender {
    client: reqwest::Client,
    config: KickRestConfig,
}

impl KickRestSender {
    /// Build a sender with a hardened `reqwest::Client` (timeouts + no redirects).
    #[must_use]
    pub fn new(config: KickRestConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self { client, config }
    }

    /// Fallible constructor returning any HTTP client build error.
    pub fn try_new(config: KickRestConfig) -> Result<Self, KickError> {
        let client = build_http_client()?;
        Ok(Self { client, config })
    }

    /// Send one chat message as the application bot (`type: "bot"`).
    pub async fn send(&self, content: &str) -> Result<SendResult, KickError> {
        send_message(&self.client, &self.config, None, content).await
    }

    /// Send one chat message as a user to `broadcaster_user_id` (`type: "user"`).
    pub async fn send_as_user(
        &self,
        broadcaster_user_id: u64,
        content: &str,
    ) -> Result<SendResult, KickError> {
        send_message(
            &self.client,
            &self.config,
            Some(broadcaster_user_id),
            content,
        )
        .await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use wiremock::matchers::{header, method, path};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn cfg_for(server: &MockServer) -> KickRestConfig {
        KickRestConfig {
            access_token: "kick-secret-token".to_string(),
            api_base: server.uri(),
        }
    }

    #[test]
    fn rest_config_debug_redacts_access_token() {
        let cfg = KickRestConfig::new("kick_SECRET_TOKEN_987");
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("SECRET_TOKEN"));
        assert!(dbg.contains("***"));
        assert!(dbg.contains(DEFAULT_API_BASE));
    }

    #[tokio::test]
    async fn send_message_bot_and_user_modes_succeed() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/chat"))
            .and(header("Authorization", "Bearer kick-secret-token"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "data": {"message_id": "m-42", "is_sent": true}
            })))
            .mount(&server)
            .await;

        let sender = KickRestSender::try_new(cfg_for(&server)).expect("sender");
        let res = sender.send("hello kick").await.expect("bot send ok");
        assert_eq!(res.http_status, 200);
        assert_eq!(res.message_id.as_deref(), Some("m-42"));

        let res2 = sender
            .send_as_user(12345, "hello user")
            .await
            .expect("user send ok");
        assert_eq!(res2.message_id.as_deref(), Some("m-42"));
    }

    #[tokio::test]
    async fn send_message_handles_errors_redirects_and_config_validation() {
        let server = MockServer::start().await;
        let sender = KickRestSender::new(cfg_for(&server));

        assert!(matches!(sender.send("").await, Err(KickError::Config(_))));
        assert!(matches!(
            sender.send_as_user(0, "hi").await,
            Err(KickError::Config(_))
        ));

        Mock::given(method("POST"))
            .and(path("/chat"))
            .respond_with(ResponseTemplate::new(429).insert_header("Retry-After", "4"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("hi").await,
            Err(KickError::RateLimited { retry_after_seconds }) if retry_after_seconds == "4"
        ));

        Mock::given(method("POST"))
            .and(path("/chat"))
            .respond_with(ResponseTemplate::new(403))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("hi").await,
            Err(KickError::AuthRejected(403))
        ));

        Mock::given(method("POST"))
            .and(path("/chat"))
            .respond_with(
                ResponseTemplate::new(302).insert_header("Location", "https://evil.example"),
            )
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(sender.send("hi").await, Err(KickError::Http(_))));

        Mock::given(method("POST"))
            .and(path("/chat"))
            .respond_with(ResponseTemplate::new(400).set_body_string("bad"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("hi").await,
            Err(KickError::ClientError { status: 400, .. })
        ));

        Mock::given(method("POST"))
            .and(path("/chat"))
            .respond_with(ResponseTemplate::new(500))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("hi").await,
            Err(KickError::ServerError(500))
        ));
    }
}
