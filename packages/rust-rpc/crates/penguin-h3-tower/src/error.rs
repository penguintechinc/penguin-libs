// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Error types for the `penguin-h3-tower` HTTP/3 bridge.

use thiserror::Error;

/// Errors produced by the HTTP/3 server, client, or TLS configuration layer.
#[derive(Debug, Error)]
pub enum H3Error {
    /// Invalid server, client, or TLS configuration.
    #[error("invalid configuration: {0}")]
    InvalidConfig(String),

    /// TLS configuration or certificate verification error.
    #[error("tls error: {0}")]
    Tls(String),

    /// QUIC transport or connection error.
    #[error("quic error: {0}")]
    Quic(String),

    /// HTTP/3 framing or stream error.
    #[error("http3 error: {0}")]
    Http3(String),

    /// Underlying I/O error.
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),

    /// Request or response body exceeded the configured byte limit.
    #[error("body size limit exceeded (max {limit} bytes)")]
    BodyTooLarge {
        /// Configured maximum body size in bytes.
        limit: usize,
    },

    /// Downstream Tower service returned an error.
    #[error("service error: {0}")]
    Service(String),
}
