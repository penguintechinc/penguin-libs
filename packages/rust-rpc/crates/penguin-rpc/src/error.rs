// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Typed Connect RPC error codes and JSON wire serialization.

use std::fmt;

use bytes::Bytes;
use http::{header, Response, StatusCode};
use http_body_util::Full;
use serde::{Deserialize, Serialize};

/// Standard Connect / gRPC status codes.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Code {
    /// The operation was canceled, typically by the caller.
    Canceled,
    /// Unknown error.
    Unknown,
    /// The client specified an invalid argument.
    InvalidArgument,
    /// The deadline expired before the operation could complete.
    DeadlineExceeded,
    /// Some requested entity was not found.
    NotFound,
    /// The entity that a client attempted to create already exists.
    AlreadyExists,
    /// The caller does not have permission to execute the specified operation.
    PermissionDenied,
    /// Some resource has been exhausted (e.g., message size limit).
    ResourceExhausted,
    /// The system is not in a state required for the operation's execution.
    FailedPrecondition,
    /// The operation was aborted.
    Aborted,
    /// The operation was attempted past the valid range.
    OutOfRange,
    /// The operation is not implemented or not supported.
    Unimplemented,
    /// Internal server error.
    Internal,
    /// The service is currently unavailable.
    Unavailable,
    /// Unrecoverable data loss or corruption.
    DataLoss,
    /// The request does not have valid authentication credentials.
    Unauthenticated,
}

impl Code {
    /// Returns the canonical Connect wire string for this error code.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Canceled => "canceled",
            Self::Unknown => "unknown",
            Self::InvalidArgument => "invalid_argument",
            Self::DeadlineExceeded => "deadline_exceeded",
            Self::NotFound => "not_found",
            Self::AlreadyExists => "already_exists",
            Self::PermissionDenied => "permission_denied",
            Self::ResourceExhausted => "resource_exhausted",
            Self::FailedPrecondition => "failed_precondition",
            Self::Aborted => "aborted",
            Self::OutOfRange => "out_of_range",
            Self::Unimplemented => "unimplemented",
            Self::Internal => "internal",
            Self::Unavailable => "unavailable",
            Self::DataLoss => "data_loss",
            Self::Unauthenticated => "unauthenticated",
        }
    }

    /// Parses a Connect wire error code string.
    pub fn from_wire_str(s: &str) -> Option<Self> {
        match s {
            "canceled" => Some(Self::Canceled),
            "unknown" => Some(Self::Unknown),
            "invalid_argument" => Some(Self::InvalidArgument),
            "deadline_exceeded" => Some(Self::DeadlineExceeded),
            "not_found" => Some(Self::NotFound),
            "already_exists" => Some(Self::AlreadyExists),
            "permission_denied" => Some(Self::PermissionDenied),
            "resource_exhausted" => Some(Self::ResourceExhausted),
            "failed_precondition" => Some(Self::FailedPrecondition),
            "aborted" => Some(Self::Aborted),
            "out_of_range" => Some(Self::OutOfRange),
            "unimplemented" => Some(Self::Unimplemented),
            "internal" => Some(Self::Internal),
            "unavailable" => Some(Self::Unavailable),
            "data_loss" => Some(Self::DataLoss),
            "unauthenticated" => Some(Self::Unauthenticated),
            _ => None,
        }
    }

    /// Maps this Connect error code to its standard HTTP status code per the
    /// Connect protocol specification.
    pub const fn http_status(self) -> StatusCode {
        match self {
            Self::Canceled => StatusCode::REQUEST_TIMEOUT,
            Self::Unknown | Self::Internal | Self::DataLoss => StatusCode::INTERNAL_SERVER_ERROR,
            Self::InvalidArgument | Self::OutOfRange => StatusCode::BAD_REQUEST,
            Self::DeadlineExceeded => StatusCode::GATEWAY_TIMEOUT,
            Self::NotFound => StatusCode::NOT_FOUND,
            Self::AlreadyExists | Self::Aborted => StatusCode::CONFLICT,
            Self::PermissionDenied => StatusCode::FORBIDDEN,
            Self::ResourceExhausted => StatusCode::TOO_MANY_REQUESTS,
            Self::FailedPrecondition => StatusCode::PRECONDITION_FAILED,
            Self::Unimplemented => StatusCode::NOT_IMPLEMENTED,
            Self::Unavailable => StatusCode::SERVICE_UNAVAILABLE,
            Self::Unauthenticated => StatusCode::UNAUTHORIZED,
        }
    }
}

impl fmt::Display for Code {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

/// Structured error detail attached to an [`RpcError`].
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ErrorDetail {
    /// Fully-qualified protobuf message type name.
    #[serde(rename = "type")]
    pub r#type: String,
    /// Base64-encoded protobuf payload.
    pub value: String,
    /// Optional human-readable JSON representation.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub debug: Option<serde_json::Value>,
}

/// Typed Connect RPC error with JSON wire serialization.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RpcError {
    /// Connect error code.
    pub code: Code,
    /// Human-readable error message (must never contain secrets or PII).
    pub message: String,
    /// Optional structured error details.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub details: Vec<ErrorDetail>,
}

impl RpcError {
    /// Creates a new [`RpcError`] with the given code and message.
    pub fn new(code: Code, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            details: Vec::new(),
        }
    }

    /// Attaches a structured [`ErrorDetail`] to this error.
    pub fn with_detail(mut self, detail: ErrorDetail) -> Self {
        self.details.push(detail);
        self
    }

    /// Creates an `invalid_argument` error.
    pub fn invalid_argument(msg: impl Into<String>) -> Self {
        Self::new(Code::InvalidArgument, msg)
    }

    /// Creates an `unauthenticated` error.
    pub fn unauthenticated(msg: impl Into<String>) -> Self {
        Self::new(Code::Unauthenticated, msg)
    }

    /// Creates a `permission_denied` error.
    pub fn permission_denied(msg: impl Into<String>) -> Self {
        Self::new(Code::PermissionDenied, msg)
    }

    /// Creates a `not_found` error.
    pub fn not_found(msg: impl Into<String>) -> Self {
        Self::new(Code::NotFound, msg)
    }

    /// Creates a `resource_exhausted` error.
    pub fn resource_exhausted(msg: impl Into<String>) -> Self {
        Self::new(Code::ResourceExhausted, msg)
    }

    /// Creates an `unimplemented` error.
    pub fn unimplemented(msg: impl Into<String>) -> Self {
        Self::new(Code::Unimplemented, msg)
    }

    /// Creates an `internal` error.
    pub fn internal(msg: impl Into<String>) -> Self {
        Self::new(Code::Internal, msg)
    }

    /// Creates an `unavailable` error.
    pub fn unavailable(msg: impl Into<String>) -> Self {
        Self::new(Code::Unavailable, msg)
    }

    /// Serializes this error into Connect's canonical JSON wire representation.
    pub fn to_wire_json(&self) -> Bytes {
        let vec = serde_json::to_vec(self).unwrap_or_else(|_| {
            br#"{"code":"internal","message":"failed to serialize rpc error"}"#.to_vec()
        });
        Bytes::from(vec)
    }

    /// Deserializes a Connect JSON error body.
    pub fn from_wire_json(bytes: &[u8]) -> Result<Self, Self> {
        serde_json::from_slice(bytes)
            .map_err(|e| Self::invalid_argument(format!("invalid connect error json: {e}")))
    }

    /// Converts this error into a Connect HTTP response (`application/json`).
    pub fn into_http_response(&self) -> Response<Full<Bytes>> {
        Response::builder()
            .status(self.code.http_status())
            .header(header::CONTENT_TYPE, "application/json")
            .body(Full::new(self.to_wire_json()))
            .expect("static connect error response builder")
    }
}

impl fmt::Display for RpcError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for RpcError {}
