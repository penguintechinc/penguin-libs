// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Error type for the YouTube connector (Live Chat poller + REST sender).

/// Errors surfaced by the YouTube Live Chat poller and REST message sender.
#[derive(Debug, thiserror::Error)]
pub enum YoutubeError {
    /// Missing or invalid configuration (empty credential, invalid `live_chat_id`, empty text).
    #[error("youtube connector config error: {0}")]
    Config(String),

    /// HTTP transport failure. Retryable.
    #[error("youtube HTTP request failed: {0}")]
    Http(String),

    /// Response body could not be decoded as expected JSON.
    #[error("youtube payload decode error: {0}")]
    Decode(String),

    /// `429 Too Many Requests` or quota exceeded. Retryable with backoff.
    #[error("youtube API rate limited, retry after {retry_after_seconds}s")]
    RateLimited {
        /// The `Retry-After` header value verbatim, or `"1"` if absent.
        retry_after_seconds: String,
    },

    /// `401`/`403` authentication or authorization failure. Non-retryable.
    #[error("youtube API rejected auth: HTTP {0}")]
    AuthRejected(u16),

    /// Other `4xx` HTTP error. Non-retryable.
    #[error("youtube HTTP client error: HTTP {status} {body}")]
    ClientError {
        /// The HTTP status code.
        status: u16,
        /// Response body, truncated to 200 characters.
        body: String,
    },

    /// `5xx` HTTP error. Retryable with backoff.
    #[error("youtube HTTP server error: HTTP {0}")]
    ServerError(u16),
}

impl YoutubeError {
    /// True when the caller should retry with backoff rather than give up.
    #[must_use]
    pub fn is_retryable(&self) -> bool {
        matches!(
            self,
            YoutubeError::Http(_)
                | YoutubeError::RateLimited { .. }
                | YoutubeError::ServerError(_)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::YoutubeError;

    #[test]
    fn retryable_classification() {
        assert!(YoutubeError::Http("timeout".into()).is_retryable());
        assert!(YoutubeError::RateLimited {
            retry_after_seconds: "5".into()
        }
        .is_retryable());
        assert!(YoutubeError::ServerError(503).is_retryable());

        assert!(!YoutubeError::Config("bad".into()).is_retryable());
        assert!(!YoutubeError::Decode("json".into()).is_retryable());
        assert!(!YoutubeError::AuthRejected(401).is_retryable());
        assert!(!YoutubeError::ClientError {
            status: 400,
            body: "bad".into()
        }
        .is_retryable());
    }
}
