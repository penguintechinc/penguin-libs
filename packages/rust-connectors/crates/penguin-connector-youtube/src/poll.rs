// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! YouTube Data API v3 Live Chat poller: calls `GET /liveChat/messages` with
//! `pageToken`, respects `pollingIntervalMillis` floor/ceiling, and applies
//! exponential backoff on `429`/`5xx`.

use std::time::Duration;

use crate::error::YoutubeError;
use crate::rest::{
    build_http_client, read_capped_body, validate_live_chat_id, DEFAULT_API_BASE,
    MAX_RESPONSE_BODY_BYTES,
};

/// Minimum allowed poll interval (1 second floor).
pub const MIN_POLL_INTERVAL: Duration = Duration::from_secs(1);

/// Maximum allowed poll interval (60 seconds ceiling).
pub const MAX_POLL_INTERVAL: Duration = Duration::from_secs(60);

/// Default poll interval when `pollingIntervalMillis` is absent.
pub const DEFAULT_POLL_INTERVAL: Duration = Duration::from_secs(5);

/// Default maximum exponential backoff on consecutive `429`/`5xx` failures (5 minutes).
pub const DEFAULT_MAX_BACKOFF: Duration = Duration::from_secs(300);

/// Authentication credential for YouTube Live Chat polling.
#[derive(Clone)]
pub enum YouTubeAuth {
    /// YouTube Data API v3 API key (`key=<api_key>` query parameter). Never logged.
    ApiKey(String),
    /// OAuth2 Bearer access token (`Authorization: Bearer <token>`). Never logged.
    BearerToken(String),
}

impl std::fmt::Debug for YouTubeAuth {
    /// Redacts the underlying secret as `***` so `{:?}` never leaks credentials.
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            YouTubeAuth::ApiKey(_) => f.debug_tuple("ApiKey").field(&"***").finish(),
            YouTubeAuth::BearerToken(_) => f.debug_tuple("BearerToken").field(&"***").finish(),
        }
    }
}

impl YouTubeAuth {
    fn is_empty(&self) -> bool {
        match self {
            YouTubeAuth::ApiKey(k) | YouTubeAuth::BearerToken(k) => k.is_empty(),
        }
    }
}

/// Configuration for [`YouTubeLiveChatReceiver`].
#[derive(Debug, Clone)]
pub struct LiveChatPollConfig {
    /// API key or OAuth2 Bearer token (redacted in `Debug`).
    pub auth: YouTubeAuth,
    /// Target YouTube `liveChatId`.
    pub live_chat_id: String,
    /// YouTube Data API v3 base URL (defaults to [`DEFAULT_API_BASE`]).
    pub api_base: String,
    /// Floor for `pollingIntervalMillis`.
    pub min_poll_interval: Duration,
    /// Ceiling for `pollingIntervalMillis`.
    pub max_poll_interval: Duration,
    /// Maximum exponential backoff duration on consecutive `429`/`5xx` errors.
    pub max_backoff: Duration,
}

impl LiveChatPollConfig {
    /// Build a config pointed at the real YouTube Data API v3 with default
    /// poll floor/ceiling and backoff cap.
    #[must_use]
    pub fn new(auth: YouTubeAuth, live_chat_id: impl Into<String>) -> Self {
        Self {
            auth,
            live_chat_id: live_chat_id.into(),
            api_base: DEFAULT_API_BASE.to_string(),
            min_poll_interval: MIN_POLL_INTERVAL,
            max_poll_interval: MAX_POLL_INTERVAL,
            max_backoff: DEFAULT_MAX_BACKOFF,
        }
    }
}

/// One normalized YouTube Live Chat message item.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LiveChatMessage {
    /// YouTube live-chat message resource id.
    pub id: String,
    /// Author's YouTube channel id.
    pub author_channel_id: String,
    /// Author's display name.
    pub author_display_name: String,
    /// Rendered display message text.
    pub message_text: String,
    /// RFC 3339 publish timestamp, if present.
    pub published_at: Option<String>,
}

/// One page returned by `liveChat/messages`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PollPage {
    /// Parsed messages in this page.
    pub messages: Vec<LiveChatMessage>,
    /// Cursor to pass as `pageToken` on the next poll.
    pub next_page_token: Option<String>,
    /// Clamped interval to wait before the next poll.
    pub next_poll_interval: Duration,
}

/// Clamp `pollingIntervalMillis` to `[floor, ceiling]`, defaulting to
/// [`DEFAULT_POLL_INTERVAL`] (also clamped) when absent.
#[must_use]
pub fn clamp_poll_interval(millis: Option<u64>, floor: Duration, ceiling: Duration) -> Duration {
    let raw = millis.map_or(DEFAULT_POLL_INTERVAL, Duration::from_millis);
    let effective_ceiling = ceiling.max(floor);
    raw.clamp(floor, effective_ceiling)
}

/// Compute saturating exponential backoff for `consecutive_failures` (`>= 1`):
/// `base * 2^(consecutive_failures - 1)`, capped at `max`.
#[must_use]
pub fn compute_backoff(consecutive_failures: u32, base: Duration, max: Duration) -> Duration {
    let shift = consecutive_failures.saturating_sub(1).min(16);
    let factor = 1u32 << shift;
    base.saturating_mul(factor).min(max.max(base))
}

fn parse_live_chat_item(item: &serde_json::Value) -> Option<LiveChatMessage> {
    let id = item.get("id")?.as_str()?.to_string();
    let snippet = item.get("snippet")?;
    let message_text = snippet
        .get("displayMessage")
        .and_then(serde_json::Value::as_str)
        .or_else(|| {
            snippet
                .get("textMessageDetails")
                .and_then(|d| d.get("messageText"))
                .and_then(serde_json::Value::as_str)
        })
        .unwrap_or_default()
        .to_string();
    let published_at = snippet
        .get("publishedAt")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);

    let author = item.get("authorDetails");
    let author_channel_id = author
        .and_then(|a| a.get("channelId"))
        .and_then(serde_json::Value::as_str)
        .or_else(|| {
            snippet
                .get("authorChannelId")
                .and_then(serde_json::Value::as_str)
        })
        .unwrap_or_default()
        .to_string();
    let author_display_name = author
        .and_then(|a| a.get("displayName"))
        .and_then(serde_json::Value::as_str)
        .unwrap_or_default()
        .to_string();

    Some(LiveChatMessage {
        id,
        author_channel_id,
        author_display_name,
        message_text,
        published_at,
    })
}

/// Live Chat poller maintaining `pageToken`, clamped `pollingIntervalMillis`,
/// and exponential backoff state across `429`/`5xx` responses.
pub struct YouTubeLiveChatReceiver {
    client: reqwest::Client,
    config: LiveChatPollConfig,
    page_token: Option<String>,
    consecutive_failures: u32,
    next_delay: Duration,
}

impl std::fmt::Debug for YouTubeLiveChatReceiver {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("YouTubeLiveChatReceiver")
            .field("config", &self.config)
            .field("has_page_token", &self.page_token.is_some())
            .field("consecutive_failures", &self.consecutive_failures)
            .field("next_delay", &self.next_delay)
            .finish_non_exhaustive()
    }
}

impl YouTubeLiveChatReceiver {
    /// Build a poller with a hardened `reqwest::Client` (timeouts + no redirects).
    #[must_use]
    pub fn new(config: LiveChatPollConfig) -> Self {
        let client = build_http_client().unwrap_or_else(|e| {
            tracing::warn!(error = %e, "falling back to default reqwest::Client");
            reqwest::Client::new()
        });
        Self {
            client,
            config,
            page_token: None,
            consecutive_failures: 0,
            next_delay: Duration::ZERO,
        }
    }

    /// Current delay recommended before the next poll (either the clamped
    /// `pollingIntervalMillis` after success or exponential backoff after
    /// `429`/`5xx`).
    #[must_use]
    pub fn next_delay(&self) -> Duration {
        self.next_delay
    }

    /// Current `pageToken` cursor, if any.
    #[must_use]
    pub fn page_token(&self) -> Option<&str> {
        self.page_token.as_deref()
    }

    /// Perform one `GET /liveChat/messages` poll immediately, advancing
    /// `pageToken` on success or increasing exponential backoff on `429`/`5xx`.
    pub async fn poll_once(&mut self) -> Result<PollPage, YoutubeError> {
        if self.config.auth.is_empty() {
            return Err(YoutubeError::Config("missing required youtube auth".into()));
        }
        validate_live_chat_id(&self.config.live_chat_id)?;

        let mut url = url::Url::parse(&format!(
            "{}/liveChat/messages",
            self.config.api_base.trim_end_matches('/')
        ))
        .map_err(|e| YoutubeError::Config(format!("invalid api_base URL: {e}")))?;

        {
            let mut pairs = url.query_pairs_mut();
            pairs.append_pair("liveChatId", &self.config.live_chat_id);
            pairs.append_pair("part", "snippet,authorDetails");
            if let Some(ref token) = self.page_token {
                pairs.append_pair("pageToken", token);
            }
            if let YouTubeAuth::ApiKey(ref key) = self.config.auth {
                pairs.append_pair("key", key);
            }
        }

        let mut req = self.client.get(url);
        if let YouTubeAuth::BearerToken(ref token) = self.config.auth {
            req = req.header("Authorization", format!("Bearer {token}"));
        }

        let response = req
            .send()
            .await
            .map_err(|e| YoutubeError::Http(e.to_string()))?;

        let status = response.status();
        if status.as_u16() == 429 {
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
            self.next_delay = compute_backoff(
                self.consecutive_failures,
                self.config.min_poll_interval,
                self.config.max_backoff,
            );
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
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
            self.next_delay = compute_backoff(
                self.consecutive_failures,
                self.config.min_poll_interval,
                self.config.max_backoff,
            );
            return Err(YoutubeError::ServerError(status.as_u16()));
        }

        let raw = read_capped_body(response, MAX_RESPONSE_BODY_BYTES).await?;
        let body: serde_json::Value =
            serde_json::from_slice(&raw).map_err(|e| YoutubeError::Decode(e.to_string()))?;

        let next_page_token = body
            .get("nextPageToken")
            .and_then(serde_json::Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_string);
        let interval_ms = body
            .get("pollingIntervalMillis")
            .and_then(serde_json::Value::as_u64);
        let next_poll_interval = clamp_poll_interval(
            interval_ms,
            self.config.min_poll_interval,
            self.config.max_poll_interval,
        );

        let messages: Vec<_> = body
            .get("items")
            .and_then(serde_json::Value::as_array)
            .map(|items| items.iter().filter_map(parse_live_chat_item).collect())
            .unwrap_or_default();

        self.page_token = next_page_token.clone();
        self.consecutive_failures = 0;
        self.next_delay = next_poll_interval;

        tracing::debug!(
            live_chat_id = %self.config.live_chat_id,
            message_count = messages.len(),
            next_poll_ms = next_poll_interval.as_millis() as u64,
            "youtube liveChat/messages polled"
        );

        Ok(PollPage {
            messages,
            next_page_token,
            next_poll_interval,
        })
    }

    /// Wait for [`Self::next_delay`] (if non-zero) and then execute [`Self::poll_once`].
    pub async fn poll_next(&mut self) -> Result<PollPage, YoutubeError> {
        if !self.next_delay.is_zero() {
            tokio::time::sleep(self.next_delay).await;
        }
        self.poll_once().await
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use wiremock::matchers::{header, method, path, query_param};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    #[test]
    fn debug_redacts_api_key_and_bearer_token() {
        let cfg1 = LiveChatPollConfig::new(
            YouTubeAuth::ApiKey("AIzaSUPERSECRET".into()),
            "Cg0KC2FiYzEyMw",
        );
        let dbg1 = format!("{cfg1:?}");
        assert!(!dbg1.contains("SUPERSECRET"));
        assert!(dbg1.contains("***"));

        let cfg2 = LiveChatPollConfig::new(
            YouTubeAuth::BearerToken("ya29.SUPERSECRET".into()),
            "Cg0KC2FiYzEyMw",
        );
        let rx = YouTubeLiveChatReceiver::new(cfg2);
        let dbg2 = format!("{rx:?}");
        assert!(!dbg2.contains("SUPERSECRET"));
        assert!(dbg2.contains("***"));
    }

    #[test]
    fn clamp_poll_interval_and_exponential_backoff() {
        assert_eq!(
            clamp_poll_interval(Some(100), MIN_POLL_INTERVAL, MAX_POLL_INTERVAL),
            MIN_POLL_INTERVAL
        );
        assert_eq!(
            clamp_poll_interval(Some(5_000), MIN_POLL_INTERVAL, MAX_POLL_INTERVAL),
            Duration::from_secs(5)
        );
        assert_eq!(
            clamp_poll_interval(Some(999_999), MIN_POLL_INTERVAL, MAX_POLL_INTERVAL),
            MAX_POLL_INTERVAL
        );
        assert_eq!(
            clamp_poll_interval(None, MIN_POLL_INTERVAL, MAX_POLL_INTERVAL),
            DEFAULT_POLL_INTERVAL
        );

        assert_eq!(
            compute_backoff(1, Duration::from_secs(1), Duration::from_secs(10)),
            Duration::from_secs(1)
        );
        assert_eq!(
            compute_backoff(2, Duration::from_secs(1), Duration::from_secs(10)),
            Duration::from_secs(2)
        );
        assert_eq!(
            compute_backoff(3, Duration::from_secs(1), Duration::from_secs(10)),
            Duration::from_secs(4)
        );
        assert_eq!(
            compute_backoff(10, Duration::from_secs(1), Duration::from_secs(10)),
            Duration::from_secs(10)
        );
    }

    #[tokio::test]
    async fn poll_once_tracks_page_token_clamps_interval_and_parses_messages() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/liveChat/messages"))
            .and(query_param("liveChatId", "Cg0KC2FiYzEyMw"))
            .and(query_param("part", "snippet,authorDetails"))
            .and(header("Authorization", "Bearer ya29.tok"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "nextPageToken": "page-2",
                "pollingIntervalMillis": 250,
                "items": [{
                    "id": "m1",
                    "snippet": {
                        "displayMessage": "first!",
                        "publishedAt": "2026-10-26T00:00:00Z"
                    },
                    "authorDetails": {
                        "channelId": "UC123",
                        "displayName": "Alice"
                    }
                }]
            })))
            .up_to_n_times(1)
            .mount(&server)
            .await;

        Mock::given(method("GET"))
            .and(path("/liveChat/messages"))
            .and(query_param("pageToken", "page-2"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "nextPageToken": "page-3",
                "pollingIntervalMillis": 120000,
                "items": []
            })))
            .up_to_n_times(1)
            .mount(&server)
            .await;

        let mut cfg = LiveChatPollConfig::new(
            YouTubeAuth::BearerToken("ya29.tok".into()),
            "Cg0KC2FiYzEyMw",
        );
        cfg.api_base = server.uri();
        let mut rx = YouTubeLiveChatReceiver::new(cfg);

        let page1 = rx.poll_once().await.expect("page 1 ok");
        assert_eq!(page1.messages.len(), 1);
        assert_eq!(page1.messages[0].id, "m1");
        assert_eq!(page1.messages[0].author_channel_id, "UC123");
        assert_eq!(page1.messages[0].author_display_name, "Alice");
        assert_eq!(page1.messages[0].message_text, "first!");
        assert_eq!(page1.next_poll_interval, MIN_POLL_INTERVAL);
        assert_eq!(rx.page_token(), Some("page-2"));

        let page2 = rx.poll_once().await.expect("page 2 ok");
        assert!(page2.messages.is_empty());
        assert_eq!(page2.next_poll_interval, MAX_POLL_INTERVAL);
        assert_eq!(rx.page_token(), Some("page-3"));
    }

    #[tokio::test]
    async fn poll_once_applies_exponential_backoff_on_429_and_5xx_and_resets_on_success() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/liveChat/messages"))
            .and(query_param("key", "api-key-1"))
            .respond_with(ResponseTemplate::new(429).insert_header("Retry-After", "2"))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(503))
            .up_to_n_times(1)
            .mount(&server)
            .await;
        Mock::given(method("GET"))
            .and(path("/liveChat/messages"))
            .respond_with(ResponseTemplate::new(200).set_body_json(serde_json::json!({
                "pollingIntervalMillis": 3000,
                "items": []
            })))
            .up_to_n_times(1)
            .mount(&server)
            .await;

        let mut cfg =
            LiveChatPollConfig::new(YouTubeAuth::ApiKey("api-key-1".into()), "Cg0KC2FiYzEyMw");
        cfg.api_base = server.uri();
        let mut rx = YouTubeLiveChatReceiver::new(cfg);

        let err1 = rx.poll_once().await.expect_err("429");
        assert!(matches!(err1, YoutubeError::RateLimited { .. }));
        assert_eq!(rx.next_delay(), Duration::from_secs(1));

        let err2 = rx.poll_once().await.expect_err("503");
        assert!(matches!(err2, YoutubeError::ServerError(503)));
        assert_eq!(rx.next_delay(), Duration::from_secs(2));

        let ok = rx.poll_once().await.expect("recovered");
        assert_eq!(ok.next_poll_interval, Duration::from_secs(3));
        assert_eq!(rx.next_delay(), Duration::from_secs(3));
    }

    #[tokio::test]
    async fn poll_once_rejects_empty_auth_and_invalid_live_chat_id() {
        let server = MockServer::start().await;
        let mut cfg = LiveChatPollConfig::new(YouTubeAuth::ApiKey(String::new()), "Cg0KC2FiYzEyMw");
        cfg.api_base = server.uri();
        let mut rx = YouTubeLiveChatReceiver::new(cfg);
        assert!(matches!(rx.poll_once().await, Err(YoutubeError::Config(_))));

        let mut bad_id_cfg =
            LiveChatPollConfig::new(YouTubeAuth::ApiKey("k".into()), "../bad/chat");
        bad_id_cfg.api_base = server.uri();
        let mut rx2 = YouTubeLiveChatReceiver::new(bad_id_cfg);
        assert!(matches!(
            rx2.poll_once().await,
            Err(YoutubeError::Config(_))
        ));
    }
}
