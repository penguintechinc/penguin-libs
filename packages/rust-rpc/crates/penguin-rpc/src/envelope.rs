// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Connect streaming envelope framing (5-byte header: 1-byte flags + u32 BE length).
//!
//! Enforces strict `max_message_size` limits prior to allocation and fails
//! closed on unknown flag bits or unsupported compression flags.

use bytes::{BufMut, Bytes, BytesMut};
use serde::{Deserialize, Serialize};

use crate::error::RpcError;

/// Fixed Connect envelope header size in bytes (1-byte flags + 4-byte u32 BE length).
pub const ENVELOPE_HEADER_LEN: usize = 5;

/// Envelope flag: uncompressed message payload.
pub const FLAG_UNCOMPRESSED: u8 = 0x00;

/// Envelope flag: compressed message payload (rejected fail-closed unless supported).
pub const FLAG_COMPRESSED: u8 = 0x01;

/// Envelope flag: end-of-stream JSON metadata/error frame.
pub const FLAG_END_STREAM: u8 = 0x02;

/// Bitmask of all flags recognized by this implementation.
const KNOWN_FLAGS_MASK: u8 = FLAG_COMPRESSED | FLAG_END_STREAM;

/// Default maximum message payload size (4 MiB).
pub const DEFAULT_MAX_MESSAGE_SIZE: usize = 4 * 1024 * 1024;

/// End-of-stream JSON payload carried in a `FLAG_END_STREAM` envelope.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct EndStreamResponse {
    /// Optional terminal RPC error.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<RpcError>,
}

/// A single Connect streaming envelope frame.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Envelope {
    /// Raw 1-byte envelope flags.
    pub flags: u8,
    /// Frame payload bytes.
    pub payload: Bytes,
}

impl Envelope {
    /// Creates an uncompressed data envelope.
    pub fn data(payload: Bytes) -> Self {
        Self {
            flags: FLAG_UNCOMPRESSED,
            payload,
        }
    }

    /// Creates an end-of-stream envelope carrying an optional terminal error.
    pub fn end_stream(error: Option<&RpcError>) -> Self {
        let body = EndStreamResponse {
            error: error.cloned(),
        };
        let payload = Bytes::from(
            serde_json::to_vec(&body).unwrap_or_else(|_| b"{}".to_vec()),
        );
        Self {
            flags: FLAG_END_STREAM,
            payload,
        }
    }

    /// Returns `true` if this envelope is an end-of-stream frame.
    pub const fn is_end_stream(&self) -> bool {
        (self.flags & FLAG_END_STREAM) != 0
    }

    /// Returns `true` if the compressed flag bit is set.
    pub const fn is_compressed(&self) -> bool {
        (self.flags & FLAG_COMPRESSED) != 0
    }

    /// Encodes this envelope into a 5-byte header + payload buffer, enforcing
    /// `max_message_size` and rejecting unknown/unsupported flags.
    pub fn encode(&self, max_message_size: usize) -> Result<Bytes, RpcError> {
        validate_flags(self.flags)?;
        if self.payload.len() > max_message_size {
            return Err(RpcError::resource_exhausted(format!(
                "envelope payload size {} exceeds limit {}",
                self.payload.len(),
                max_message_size
            )));
        }
        let len_u32 = u32::try_from(self.payload.len())
            .map_err(|_| RpcError::resource_exhausted("envelope payload exceeds u32::MAX"))?;

        let mut out = BytesMut::with_capacity(ENVELOPE_HEADER_LEN + self.payload.len());
        out.put_u8(self.flags);
        out.put_u32(len_u32);
        out.extend_from_slice(&self.payload);
        Ok(out.freeze())
    }

    /// Decodes a single Connect envelope from the start of `buf`, returning the
    /// decoded envelope and the total number of bytes consumed.
    pub fn decode_one(buf: &[u8], max_message_size: usize) -> Result<(Self, usize), RpcError> {
        if buf.len() < ENVELOPE_HEADER_LEN {
            return Err(RpcError::invalid_argument(format!(
                "truncated envelope header: expected at least {ENVELOPE_HEADER_LEN} bytes, got {}",
                buf.len()
            )));
        }

        let flags = buf[0];
        validate_flags(flags)?;

        let payload_len = u32::from_be_bytes([buf[1], buf[2], buf[3], buf[4]]) as usize;
        if payload_len > max_message_size {
            return Err(RpcError::resource_exhausted(format!(
                "envelope payload size {payload_len} exceeds limit {max_message_size}"
            )));
        }

        let total = ENVELOPE_HEADER_LEN
            .checked_add(payload_len)
            .ok_or_else(|| RpcError::resource_exhausted("envelope length overflow"))?;
        if buf.len() < total {
            return Err(RpcError::invalid_argument(format!(
                "truncated envelope payload: expected {payload_len} bytes, got {}",
                buf.len() - ENVELOPE_HEADER_LEN
            )));
        }

        let payload = Bytes::copy_from_slice(&buf[ENVELOPE_HEADER_LEN..total]);
        Ok((Self { flags, payload }, total))
    }

    /// Decodes all sequential envelopes in `buf`. Fails closed if any trailing
    /// truncated bytes remain or any frame violates limits/flags.
    pub fn decode_all(buf: &[u8], max_message_size: usize) -> Result<Vec<Self>, RpcError> {
        let mut offset = 0;
        let mut frames = Vec::new();
        while offset < buf.len() {
            let (frame, consumed) = Self::decode_one(&buf[offset..], max_message_size)?;
            offset += consumed;
            frames.push(frame);
        }
        Ok(frames)
    }

    /// Encodes a slice of envelopes into a single contiguous byte buffer.
    pub fn encode_all(envelopes: &[Self], max_message_size: usize) -> Result<Bytes, RpcError> {
        let mut out = BytesMut::new();
        for env in envelopes {
            let encoded = env.encode(max_message_size)?;
            out.extend_from_slice(&encoded);
        }
        Ok(out.freeze())
    }

    /// Parses an end-of-stream envelope's JSON payload.
    pub fn decode_end_stream(&self) -> Result<EndStreamResponse, RpcError> {
        if !self.is_end_stream() {
            return Err(RpcError::invalid_argument(
                "envelope does not have end-of-stream flag set",
            ));
        }
        serde_json::from_slice(&self.payload)
            .map_err(|e| RpcError::invalid_argument(format!("invalid end-stream json: {e}")))
    }
}

fn validate_flags(flags: u8) -> Result<(), RpcError> {
    if (flags & !KNOWN_FLAGS_MASK) != 0 {
        return Err(RpcError::invalid_argument(format!(
            "unknown envelope flag bits: 0x{flags:02x}"
        )));
    }
    if (flags & FLAG_COMPRESSED) != 0 {
        return Err(RpcError::unimplemented(
            "compressed connect envelopes are not supported",
        ));
    }
    Ok(())
}
