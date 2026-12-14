// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! YouTube Data API v3 REST message sender: `POST /liveChat/messages?part=snippet`.

use std::time::Duration;

use crate::error::YoutubeError;

/// Default YouTube Data API v3 base URL.
pub const DEFAULT_API_BASE: &str = "https://www.googleapis.com/youtube/v3";

/// Default TCP/TLS connect timeout for YouTube HTTP requests.
pub const DEFAULT_CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// Default end-to-end request timeout for YouTube HTTP requests.
pub const DEFAULT_REQUEST_TIMEOUT: Duration = Duration::from_secs(30);

/// Maximum response body bytes read from YouTube HTTP endpoints (256 KiB).
pub const MAX_RESPONSE_BODY_BYTES: usize = 256 * 1024;

/// Validate a YouTube `live_chat_id`: 1–256 ASCII alphanumeric, `-`, `_`, or `.`
/// characters (no whitespace, path separators, or control characters).
pub fn validate_live_chat_id(live_chat_id: &str) -> Result<(), YoutubeError> {
    if live_chat_id.is_empty() {
        return Err(YoutubeError::Config("missing required live_chat_id".into()));
    }
    if live_chat_id.len() > 256
        || live_chat_id.contains("..")
        || !live_chat_id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_' || b == b'.')
    {
        return Err(YoutubeError::Config(
            "invalid live_chat_id: expected 1-256 safe ASCII identifier characters".into(),
        ));
    }
    Ok(())
}

/// Build a hardened `reqwest::Client` with connect/request timeouts and
/// redirects disabled (`redirect::Policy::none()`).
pub fn build_http_client() -> Result<reqwest::Client, YoutubeError> {
    reqwest::Client::builder()
        .connect_timeout(DEFAULT_CONNECT_TIMEOUT)
        .timeout(DEFAULT_REQUEST_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|e| YoutubeError::Config(format!("failed to build HTTP client: {e}")))
}

pub(crate) async fn read_capped_body(
    mut response: reqwest::Response,
    max_bytes: usize,
) -> Result<Vec<u8>, YoutubeError> {
    let mut buf = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|e| YoutubeError::Http(e.to_string()))?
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

/// Configuration for [`YouTubeRestSender`].
#[derive(Clone)]
pub struct YouTubeRestConfig {
    /// OAuth2 Bearer access token. Never logged.
    pub access_token: String,
    /// YouTube Data API v3 base URL (defaults to [`DEFAULT_API_BASE`]).
    pub api_base: String,
}

impl std::fmt::Debug for YouTubeRestConfig {
    /// Redacts `access_token` as `***` so `{:?}` never leaks credentials.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("YouTubeRestConfig")
            .field("access_token", &"***")
            .field("api_base", &self.api_base)
            .finish()
    }
}

impl YouTubeRestConfig {
    /// Build a config pointed at the real YouTube Data API v3.
    #[must_use]
    pub fn new(access_token: impl Into<String>) -> Self {
        Self {
            access_token: access_token.into(),
            api_base: DEFAULT_API_BASE.to_string(),
        }
    }
}

/// Outcome of a successful `liveChatMessages.insert` call.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SendResult {
    /// HTTP status returned by YouTube (always `2xx`).
    pub http_status: u16,
    /// Created live-chat message resource id, if present.
    pub message_id: Option<String>,
}

/// Send one chat message via YouTube Data API v3 `liveChatMessages.insert`.
pub async fn send_message(
    client: &reqwest::Client,
    cfg: &YouTubeRestConfig,
    live_chat_id: &str,
    text: &str,
) -> Result<SendResult, YoutubeError> {
    if cfg.access_token.is_empty() {
        return Err(YoutubeError::Config("missing required access_token".into()));
    }
    validate_live_chat_id(live_chat_id)?;
    if text.is_empty() {
        return Err(YoutubeError::Config("missing required text".into()));
    }

    let url = format!(
        "{}/liveChat/messages?part=snippet",
        cfg.api_base.trim_end_matches('/')
    );
    let response = client
        .post(&url)
        .header("Authorization", format!("Bearer {}", cfg.access_token))
        .json(&serde_json::json!({
            "snippet": {
                "liveChatId": live_chat_id,
                "type": "textMessageEvent",
                "textMessageDetails": {
                    "messageText": text,
                },
            }
        }))
        .send()
        .await
        .map_err(|e| YoutubeError::Http(e.to_string()))?;

    let status = response.status();
    if status.as_u16() == 429 {
        let retry_after = response
            .headers()
            .get("Retry-After")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("1")
            .to_string();
        return Err(YoutubeError::RateLimited {
            retry_after_seconds: retry_after,
        });
    }
    if status.as_u16() == 401 || status.as_u16() == 403 {
        return Err(YoutubeError::AuthRejected(status.as_u16()));
    }
    if status.is_redirection() {
        return Err(YoutubeError::Http(format!(
            "unexpected redirect HTTP {}",
            status.as_u16()
        )));
    }
    if status.is_client_error() {
        let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES)
            .await
            .unwrap_or_default();
        let body = String::from_utf8_lossy(&raw);
        return Err(YoutubeError::ClientError {
            status: status.as_u16(),
            body: body.chars().take(200).collect(),
        });
    }
    if status.is_server_error() {
        return Err(YoutubeError::ServerError(status.as_u16()));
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

/// Sender pairing a hardened `reqwest::Client` with [`YouTubeRestConfig`].
pub struct YouTubeRestSender {
    client: reqwest::Client,
    config: YouTubeRestConfig,
}

impl YouTubeRestSender {
    /// Build a sender with a hardened `reqwest::Client` (timeouts + no redirects).
    #[must_use]
    pub fn new(config: YouTubeRestConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self { client, config }
    }

    /// Fallible constructor returning any HTTP client build error.
    pub fn try_new(config: YouTubeRestConfig) -> Result<Self, YoutubeError> {
        let client = build_http_client()?;
        Ok(Self { client, config })
    }

    /// Send one chat message to `live_chat_id`.
    pub async fn send(&self, live_chat_id: &str, text: &str) -> Result<SendResult, YoutubeError> {
        send_message(&self.client, &self.config, live_chat_id, text).await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use wiremock::matchers::{header, method, path, query_param};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn cfg_for(server: &MockServer) -> YouTubeRestConfig {
        YouTubeRestConfig {
            access_token: "ya29.secret-token".to_string(),
            api_base: server.uri(),
        }
    }

    #[test]
    fn validate_live_chat_id_accepts_valid_and_rejects_bad() {
        for ok in ["Cg0KC2FiYzEyM194eXo", "chat-1.a_b"] {
            assert!(validate_live_chat_id(ok).is_ok(), "{ok}");
        }
        let long = "a".repeat(257);
        for bad in [
            "",
            "../other",
            "id with space",
            "a/b",
            "a\r\nb",
            long.as_str(),
        ] {
            assert!(matches!(
                validate_live_chat_id(bad),
                Err(YoutubeError::Config(_))
            ));
        }
    }

    #[test]
    fn rest_config_debug_redacts_access_token() {
        let cfg = YouTubeRestConfig::new("ya29.SUPERSECRET999");
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("SUPERSECRET"));
        assert!(dbg.contains("***"));
        assert!(dbg.contains(DEFAULT_API_BASE));
    }

    #[tokio::test]
    async fn send_message_success_parses_id() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .and(query_param("part", "snippet"))
            .and(header("Authorization", "Bearer ya29.secret-token"))
            .respond_with(
                ResponseTemplate::new(200).set_body_json(serde_json::json!({"id": "LCC.msg1"})),
            )
            .mount(&server)
            .await;

        let sender = YouTubeRestSender::try_new(cfg_for(&server)).expect("sender");
        let res = sender
            .send("Cg0KC2FiYzEyMw", "hello youtube")
            .await
            .expect("send ok");
        assert_eq!(res.http_status, 200);
        assert_eq!(res.message_id.as_deref(), Some("LCC.msg1"));
    }

    #[tokio::test]
    async fn send_message_handles_errors_and_redirects() {
        let server = MockServer::start().await;
        let sender = YouTubeRestSender::new(cfg_for(&server));

        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "").await,
            Err(YoutubeError::Config(_))
        ));

        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(429).insert_header("Retry-After", "10"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "hi").await,
            Err(YoutubeError::RateLimited { retry_after_seconds }) if retry_after_seconds == "10"
        ));

        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(401))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "hi").await,
            Err(YoutubeError::AuthRejected(401))
        ));

        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .respond_with(
                ResponseTemplate::new(302).insert_header("Location", "https://evil.example"),
            )
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "hi").await,
            Err(YoutubeError::Http(_))
        ));

        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(400).set_body_string("bad"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "hi").await,
            Err(YoutubeError::ClientError { status: 400, .. })
        ));

        Mock::given(method("POST"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(503))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        assert!(matches!(
            sender.send("Cg0KC2FiYzEyMw", "hi").await,
            Err(YoutubeError::ServerError(503))
        ));
    }
}
