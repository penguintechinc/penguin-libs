// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Protobuf (`prost`) and JSON (`serde_json`) codecs plus Connect Content-Type
//! negotiation.

use bytes::Bytes;
use prost::Message;
use serde::de::DeserializeOwned;
use serde::Serialize;

use crate::error::RpcError;

/// Unary protobuf Content-Type.
pub const CONTENT_TYPE_PROTO: &str = "application/proto";

/// Unary JSON Content-Type.
pub const CONTENT_TYPE_JSON: &str = "application/json";

/// Streaming protobuf Content-Type.
pub const CONTENT_TYPE_CONNECT_PROTO: &str = "application/connect+proto";

/// Streaming JSON Content-Type.
pub const CONTENT_TYPE_CONNECT_JSON: &str = "application/connect+json";

/// Wire serialization format negotiated from `Content-Type`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum CodecFormat {
    /// Binary Protocol Buffers (`prost`).
    Proto,
    /// Canonical JSON (`serde_json`).
    Json,
}

/// RPC transport framing mode negotiated from `Content-Type`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum StreamMode {
    /// Unframed single-message unary request/response.
    Unary,
    /// Connect 5-byte envelope-framed streaming request/response.
    Streaming,
}

/// Result of negotiating a Connect `Content-Type` header.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct NegotiatedContentType {
    /// Unary or streaming framing mode.
    pub mode: StreamMode,
    /// Protobuf or JSON payload format.
    pub format: CodecFormat,
}

impl NegotiatedContentType {
    /// Parses a `Content-Type` header value into its Connect mode and format.
    ///
    /// Optional parameters (such as `; charset=utf-8`) are stripped before
    /// case-insensitive media-type matching. Missing or unrecognized media
    /// types fail closed with `Code::InvalidArgument`.
    pub fn parse(header_value: Option<&str>) -> Result<Self, RpcError> {
        let raw = header_value
            .ok_or_else(|| RpcError::invalid_argument("missing required Content-Type header"))?;
        let media_type = raw
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        match media_type.as_str() {
            CONTENT_TYPE_PROTO => Ok(Self {
                mode: StreamMode::Unary,
                format: CodecFormat::Proto,
            }),
            CONTENT_TYPE_JSON => Ok(Self {
                mode: StreamMode::Unary,
                format: CodecFormat::Json,
            }),
            CONTENT_TYPE_CONNECT_PROTO => Ok(Self {
                mode: StreamMode::Streaming,
                format: CodecFormat::Proto,
            }),
            CONTENT_TYPE_CONNECT_JSON => Ok(Self {
                mode: StreamMode::Streaming,
                format: CodecFormat::Json,
            }),
            other => Err(RpcError::invalid_argument(format!(
                "unsupported Content-Type: {other}"
            ))),
        }
    }

    /// Returns the canonical `Content-Type` header value for this mode/format.
    pub const fn header_value(self) -> &'static str {
        match (self.mode, self.format) {
            (StreamMode::Unary, CodecFormat::Proto) => CONTENT_TYPE_PROTO,
            (StreamMode::Unary, CodecFormat::Json) => CONTENT_TYPE_JSON,
            (StreamMode::Streaming, CodecFormat::Proto) => CONTENT_TYPE_CONNECT_PROTO,
            (StreamMode::Streaming, CodecFormat::Json) => CONTENT_TYPE_CONNECT_JSON,
        }
    }
}

/// Encodes a message using the negotiated [`CodecFormat`] while enforcing
/// `max_message_size`.
pub fn encode_message<T>(
    msg: &T,
    format: CodecFormat,
    max_message_size: usize,
) -> Result<Bytes, RpcError>
where
    T: Message + Serialize,
{
    let encoded = match format {
        CodecFormat::Proto => Bytes::from(msg.encode_to_vec()),
        CodecFormat::Json => {
            let vec = serde_json::to_vec(msg)
                .map_err(|e| RpcError::internal(format!("failed to serialize json: {e}")))?;
            Bytes::from(vec)
        }
    };
    if encoded.len() > max_message_size {
        return Err(RpcError::resource_exhausted(format!(
            "encoded message size {} exceeds limit {}",
            encoded.len(),
            max_message_size
        )));
    }
    Ok(encoded)
}

/// Decodes a message using the negotiated [`CodecFormat`] while enforcing
/// `max_message_size`.
pub fn decode_message<T>(
    bytes: &[u8],
    format: CodecFormat,
    max_message_size: usize,
) -> Result<T, RpcError>
where
    T: Message + Default + DeserializeOwned,
{
    if bytes.len() > max_message_size {
        return Err(RpcError::resource_exhausted(format!(
            "incoming message size {} exceeds limit {}",
            bytes.len(),
            max_message_size
        )));
    }
    match format {
        CodecFormat::Proto => T::decode(bytes)
            .map_err(|e| RpcError::invalid_argument(format!("invalid protobuf payload: {e}"))),
        CodecFormat::Json => {
            if bytes.is_empty() {
                serde_json::from_slice(b"{}")
                    .map_err(|e| RpcError::invalid_argument(format!("invalid json payload: {e}")))
            } else {
                serde_json::from_slice(bytes)
                    .map_err(|e| RpcError::invalid_argument(format!("invalid json payload: {e}")))
            }
        }
    }
}
