// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Built-in `prpc.health.v1.HealthService` handler and `/healthz` endpoint.
//!
//! Mirrors `proto/prpc/health/v1/health.proto` and `packages/go-rpc/health`.

use std::collections::HashMap;
use std::sync::{Arc, RwLock};
use std::time::Duration;

use bytes::Bytes;
use http::{header, Response, StatusCode};
use http_body_util::Full;
use serde::{Deserialize, Serialize};
use tokio::sync::broadcast;

use crate::codec::{decode_message, encode_message, CodecFormat, NegotiatedContentType, StreamMode};
use crate::envelope::Envelope;
use crate::error::RpcError;

/// Connect procedure path for unary health checks.
pub const HEALTH_CHECK_PROCEDURE: &str = "/prpc.health.v1.HealthService/Check";

/// Connect procedure path for streaming health watch.
pub const HEALTH_WATCH_PROCEDURE: &str = "/prpc.health.v1.HealthService/Watch";

/// HTTP path for plain liveness/readiness probes.
pub const HEALTHZ_PATH: &str = "/healthz";

/// Serving status enum matching `prpc.health.v1.ServingStatus`.
#[derive(
    Clone, Copy, Debug, PartialEq, Eq, Hash, prost::Enumeration, Serialize, Deserialize,
)]
#[repr(i32)]
pub enum ServingStatus {
    /// No status recorded for this service.
    #[serde(rename = "SERVING_STATUS_UNSPECIFIED")]
    Unspecified = 0,
    /// Service is healthy and serving traffic.
    #[serde(rename = "SERVING_STATUS_SERVING")]
    Serving = 1,
    /// Service is unhealthy or draining.
    #[serde(rename = "SERVING_STATUS_NOT_SERVING")]
    NotServing = 2,
}

/// Request message matching `prpc.health.v1.CheckRequest`.
#[derive(Clone, PartialEq, Eq, prost::Message, Serialize, Deserialize)]
pub struct CheckRequest {
    /// Target service name; empty string queries whole-process health.
    #[prost(string, tag = "1")]
    #[serde(default)]
    pub service: String,
}

/// Response message matching `prpc.health.v1.CheckResponse`.
#[derive(Clone, PartialEq, Eq, prost::Message, Serialize, Deserialize)]
pub struct CheckResponse {
    /// Current serving status encoded as `ServingStatus` i32 discriminant.
    #[prost(enumeration = "ServingStatus", tag = "1")]
    pub status: i32,
}

impl CheckResponse {
    /// Creates a response with the given [`ServingStatus`].
    pub fn new(status: ServingStatus) -> Self {
        Self {
            status: status as i32,
        }
    }

    /// Returns the typed [`ServingStatus`], defaulting unknown values to
    /// [`ServingStatus::Unspecified`].
    pub fn serving_status(&self) -> ServingStatus {
        ServingStatus::try_from(self.status).unwrap_or(ServingStatus::Unspecified)
    }
}

/// Thread-safe registry of per-service health statuses.
///
/// The empty-string key `""` represents whole-process health and is initialized
/// to [`ServingStatus::Serving`].
#[derive(Clone, Debug)]
pub struct HealthChecker {
    statuses: Arc<RwLock<HashMap<String, ServingStatus>>>,
    updates: broadcast::Sender<(String, ServingStatus)>,
}

impl Default for HealthChecker {
    fn default() -> Self {
        Self::new()
    }
}

impl HealthChecker {
    /// Creates a new [`HealthChecker`] with whole-process health (`""`) set to
    /// [`ServingStatus::Serving`].
    pub fn new() -> Self {
        let mut map = HashMap::new();
        map.insert(String::new(), ServingStatus::Serving);
        let (tx, _rx) = broadcast::channel(64);
        Self {
            statuses: Arc::new(RwLock::new(map)),
            updates: tx,
        }
    }

    /// Updates the serving status for `service` and notifies active watch
    /// subscribers.
    pub fn set_status(&self, service: impl Into<String>, status: ServingStatus) {
        let key = service.into();
        if let Ok(mut guard) = self.statuses.write() {
            guard.insert(key.clone(), status);
        }
        let _ = self.updates.send((key, status));
    }

    /// Returns the recorded serving status for `service`, if any.
    pub fn get_status(&self, service: &str) -> Option<ServingStatus> {
        self.statuses
            .read()
            .ok()
            .and_then(|guard| guard.get(service).copied())
    }

    /// Subscribes to subsequent health status updates.
    pub fn subscribe(&self) -> broadcast::Receiver<(String, ServingStatus)> {
        self.updates.subscribe()
    }
}

/// Handler implementing `prpc.health.v1.HealthService` and `GET /healthz`.
#[derive(Clone, Debug)]
pub struct HealthService {
    checker: HealthChecker,
}

impl HealthService {
    /// Creates a new [`HealthService`] backed by `checker`.
    pub fn new(checker: HealthChecker) -> Self {
        Self { checker }
    }

    /// Returns a reference to the underlying [`HealthChecker`].
    pub fn checker(&self) -> &HealthChecker {
        &self.checker
    }

    /// Executes a unary `Check` RPC.
    pub fn check(&self, req: &CheckRequest) -> CheckResponse {
        let status = self
            .checker
            .get_status(&req.service)
            .unwrap_or(ServingStatus::Unspecified);
        CheckResponse::new(status)
    }

    /// Handles a Connect `Check` HTTP request (protobuf or JSON).
    pub fn handle_check_http(
        &self,
        content_type: Option<&str>,
        body: &[u8],
        max_message_size: usize,
    ) -> Response<Full<Bytes>> {
        let negotiated = match NegotiatedContentType::parse(content_type) {
            Ok(n) if n.mode == StreamMode::Unary => n,
            Ok(_) => {
                return RpcError::invalid_argument("Check requires unary Content-Type")
                    .into_http_response();
            }
            Err(err) => return err.into_http_response(),
        };

        let req: CheckRequest = match decode_message(body, negotiated.format, max_message_size) {
            Ok(r) => r,
            Err(err) => return err.into_http_response(),
        };

        let resp = self.check(&req);
        let payload = match encode_message(&resp, negotiated.format, max_message_size) {
            Ok(bytes) => bytes,
            Err(err) => return err.into_http_response(),
        };

        Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, negotiated.header_value())
            .body(Full::new(payload))
            .expect("static health check response builder")
    }

    /// Handles a Connect server-streaming `Watch` HTTP request, emitting the
    /// current status and any updates arriving within `watch_window` followed
    /// by a clean end-of-stream envelope.
    pub async fn handle_watch_http(
        &self,
        content_type: Option<&str>,
        body: &[u8],
        max_message_size: usize,
        watch_window: Duration,
    ) -> Response<Full<Bytes>> {
        let negotiated = match NegotiatedContentType::parse(content_type) {
            Ok(n) if n.mode == StreamMode::Streaming => n,
            Ok(_) => {
                return RpcError::invalid_argument(
                    "Watch requires streaming Connect Content-Type",
                )
                .into_http_response();
            }
            Err(err) => return err.into_http_response(),
        };

        let frames = match Envelope::decode_all(body, max_message_size) {
            Ok(f) => f,
            Err(err) => return err.into_http_response(),
        };
        if frames.len() != 1 || frames[0].is_end_stream() {
            return RpcError::invalid_argument(
                "Watch request must contain exactly one data envelope",
            )
            .into_http_response();
        }

        let req: CheckRequest =
            match decode_message(&frames[0].payload, negotiated.format, max_message_size) {
                Ok(r) => r,
                Err(err) => return err.into_http_response(),
            };

        let mut rx = self.checker.subscribe();
        let initial = self.check(&req);
        let mut out_frames = Vec::new();
        match encode_message(&initial, negotiated.format, max_message_size) {
            Ok(bytes) => out_frames.push(Envelope::data(bytes)),
            Err(err) => return err.into_http_response(),
        }

        if !watch_window.is_zero() {
            let deadline = tokio::time::Instant::now() + watch_window;
            loop {
                match tokio::time::timeout_at(deadline, rx.recv()).await {
                    Ok(Ok((svc, status))) if svc == req.service => {
                        let msg = CheckResponse::new(status);
                        match encode_message(&msg, negotiated.format, max_message_size) {
                            Ok(bytes) => out_frames.push(Envelope::data(bytes)),
                            Err(err) => {
                                out_frames.push(Envelope::end_stream(Some(&err)));
                                break;
                            }
                        }
                    }
                    Ok(Ok(_)) => continue,
                    _ => break,
                }
            }
        }

        if !out_frames.last().is_some_and(Envelope::is_end_stream) {
            out_frames.push(Envelope::end_stream(None));
        }

        let encoded = match Envelope::encode_all(&out_frames, max_message_size) {
            Ok(bytes) => bytes,
            Err(err) => return err.into_http_response(),
        };

        Response::builder()
            .status(StatusCode::OK)
            .header(header::CONTENT_TYPE, negotiated.header_value())
            .body(Full::new(encoded))
            .expect("static health watch response builder")
    }

    /// Handles a plain `GET /healthz` probe.
    pub fn handle_healthz(&self) -> Response<Full<Bytes>> {
        let status = self
            .checker
            .get_status("")
            .unwrap_or(ServingStatus::Unspecified);
        let http_status = if status == ServingStatus::Serving {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        };
        let payload = encode_message(
            &CheckResponse::new(status),
            CodecFormat::Json,
            1024,
        )
        .unwrap_or_else(|_| Bytes::from_static(b"{}"));

        Response::builder()
            .status(http_status)
            .header(header::CONTENT_TYPE, "application/json")
            .body(Full::new(payload))
            .expect("static healthz response builder")
    }
}
