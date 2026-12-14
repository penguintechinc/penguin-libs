// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Error type for the Slack connector (Socket Mode receiver + REST sender).

/// Errors surfaced by the Slack Socket Mode client and REST message sender.
#[derive(Debug, thiserror::Error)]
pub enum SlackError {
    /// Missing or invalid configuration (empty token, invalid channel, unsafe WS URL).
    #[error("slack connector config error: {0}")]
    Config(String),

    /// Transport-level WebSocket failure. Retryable.
    #[error("slack socket transport error: {0}")]
    Transport(String),

    /// A frame or HTTP payload could not be decoded as expected JSON.
    #[error("slack payload decode error: {0}")]
    Decode(String),

    /// Slack sent a `disconnect` envelope asking the client to open a fresh
    /// Socket Mode connection. Retryable.
    #[error("slack socket mode requested disconnect: {reason}")]
    DisconnectRequested {
        /// Server-supplied disconnect reason (e.g. `refresh_requested`).
        reason: String,
    },

    /// HTTP transport failure. Retryable.
    #[error("slack HTTP request failed: {0}")]
    Http(String),

    /// `429 Too Many Requests`. Retryable.
    #[error("slack API rate limited, retry after {retry_after_seconds}s")]
    RateLimited {
        /// The `Retry-After` header value verbatim.
        retry_after_seconds: String,
    },

    /// `401`/`403` authentication failure. Non-retryable.
    #[error("slack API rejected auth: HTTP {0}")]
    AuthRejected(u16),

    /// Slack returned HTTP 200 with `"ok": false` and an API error code.
    #[error("slack API returned ok=false: {error}")]
    ApiError {
        /// Slack's `error` field (e.g. `channel_not_found`, `invalid_auth`).
        error: String,
    },

    /// Other `4xx` HTTP error. Non-retryable.
    #[error("slack HTTP client error: HTTP {status} {body}")]
    ClientError {
        /// The HTTP status code.
        status: u16,
        /// Response body, truncated to 200 characters.
        body: String,
    },

    /// `5xx` HTTP error. Retryable.
    #[error("slack HTTP server error: HTTP {0}")]
    ServerError(u16),
}

impl SlackError {
    /// True when the caller should retry with backoff rather than give up.
    #[must_use]
    pub fn is_retryable(&self) -> bool {
        matches!(
            self,
            SlackError::Transport(_)
                | SlackError::DisconnectRequested { .. }
                | SlackError::Http(_)
                | SlackError::RateLimited { .. }
                | SlackError::ServerError(_)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::SlackError;

    #[test]
    fn retryable_classification() {
        assert!(SlackError::Transport("eof".into()).is_retryable());
        assert!(SlackError::DisconnectRequested {
            reason: "refresh_requested".into()
        }
        .is_retryable());
        assert!(SlackError::Http("timeout".into()).is_retryable());
        assert!(SlackError::RateLimited {
            retry_after_seconds: "2".into()
        }
        .is_retryable());
        assert!(SlackError::ServerError(503).is_retryable());

        assert!(!SlackError::Config("bad".into()).is_retryable());
        assert!(!SlackError::Decode("json".into()).is_retryable());
        assert!(!SlackError::AuthRejected(401).is_retryable());
        assert!(!SlackError::ApiError {
            error: "channel_not_found".into()
        }
        .is_retryable());
        assert!(!SlackError::ClientError {
            status: 400,
            body: "bad".into()
        }
        .is_retryable());
    }
}
