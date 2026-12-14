// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Error type for the Kick connector (Pusher receiver, webhook verifier, REST sender).

/// Errors surfaced by the Kick Pusher client, webhook verifier, and REST sender.
#[derive(Debug, thiserror::Error)]
pub enum KickError {
    /// Missing or invalid configuration (empty token, invalid chatroom id, unsafe URL).
    #[error("kick connector config error: {0}")]
    Config(String),

    /// Transport-level WebSocket failure. Retryable.
    #[error("kick pusher transport error: {0}")]
    Transport(String),

    /// A Pusher frame or HTTP payload could not be decoded as expected JSON.
    #[error("kick payload decode error: {0}")]
    Decode(String),

    /// HTTP transport failure. Retryable.
    #[error("kick HTTP request failed: {0}")]
    Http(String),

    /// `429 Too Many Requests`. Retryable.
    #[error("kick API rate limited, retry after {retry_after_seconds}s")]
    RateLimited {
        /// The `Retry-After` header value verbatim.
        retry_after_seconds: String,
    },

    /// `401`/`403` authentication failure. Non-retryable.
    #[error("kick API rejected auth: HTTP {0}")]
    AuthRejected(u16),

    /// Other `4xx` HTTP error. Non-retryable.
    #[error("kick HTTP client error: HTTP {status} {body}")]
    ClientError {
        /// The HTTP status code.
        status: u16,
        /// Response body, truncated to 200 characters.
        body: String,
    },

    /// `5xx` HTTP error. Retryable.
    #[error("kick HTTP server error: HTTP {0}")]
    ServerError(u16),
}

impl KickError {
    /// True when the caller should retry with backoff rather than give up.
    #[must_use]
    pub fn is_retryable(&self) -> bool {
        matches!(
            self,
            KickError::Transport(_)
                | KickError::Http(_)
                | KickError::RateLimited { .. }
                | KickError::ServerError(_)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::KickError;

    #[test]
    fn retryable_classification() {
        assert!(KickError::Transport("eof".into()).is_retryable());
        assert!(KickError::Http("timeout".into()).is_retryable());
        assert!(KickError::RateLimited {
            retry_after_seconds: "2".into()
        }
        .is_retryable());
        assert!(KickError::ServerError(503).is_retryable());

        assert!(!KickError::Config("bad".into()).is_retryable());
        assert!(!KickError::Decode("json".into()).is_retryable());
        assert!(!KickError::AuthRejected(401).is_retryable());
        assert!(!KickError::ClientError {
            status: 400,
            body: "bad".into()
        }
        .is_retryable());
    }
}
