// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Connect RPC [`ServiceRouter`] mounting unary, server-streaming, health, and
//! raw Tower services.

use std::collections::HashMap;
use std::convert::Infallible;
use std::fmt;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;

use bytes::Bytes;
use http::{header, Method, Request, Response, StatusCode};
use http_body_util::Full;
use prost::Message;
use serde::de::DeserializeOwned;
use serde::Serialize;
use tower::{Service, ServiceExt};

use crate::codec::{decode_message, encode_message, NegotiatedContentType, StreamMode};
use crate::envelope::{Envelope, DEFAULT_MAX_MESSAGE_SIZE};
use crate::error::RpcError;
use crate::health::{
    HealthChecker, HealthService, HEALTHZ_PATH, HEALTH_CHECK_PROCEDURE, HEALTH_WATCH_PROCEDURE,
};

type BoxFuture<T> = Pin<Box<dyn Future<Output = T> + Send + 'static>>;
type RouteHandler =
    Arc<dyn Fn(Request<Bytes>, usize) -> BoxFuture<Response<Full<Bytes>>> + Send + Sync>;

/// Tower [`Service`] router dispatching Connect RPC procedures and mounted
/// Tower services.
#[derive(Clone)]
pub struct ServiceRouter {
    routes: HashMap<String, RouteHandler>,
    health: Option<HealthService>,
    max_message_size: usize,
    health_watch_window: Duration,
}

impl Default for ServiceRouter {
    fn default() -> Self {
        Self::new()
    }
}

impl fmt::Debug for ServiceRouter {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ServiceRouter")
            .field("route_count", &self.routes.len())
            .field("health_mounted", &self.health.is_some())
            .field("max_message_size", &self.max_message_size)
            .finish()
    }
}

impl ServiceRouter {
    /// Creates an empty router with [`DEFAULT_MAX_MESSAGE_SIZE`].
    pub fn new() -> Self {
        Self {
            routes: HashMap::new(),
            health: None,
            max_message_size: DEFAULT_MAX_MESSAGE_SIZE,
            health_watch_window: Duration::from_millis(50),
        }
    }

    /// Sets the maximum decoded/encoded RPC message size in bytes.
    pub fn with_max_message_size(mut self, max_bytes: usize) -> Self {
        self.max_message_size = max_bytes;
        self
    }

    /// Configures how long `HealthService/Watch` collects status transitions
    /// before closing the stream response.
    pub fn with_health_watch_window(mut self, window: Duration) -> Self {
        self.health_watch_window = window;
        self
    }

    /// Mounts the built-in `prpc.health.v1.HealthService` (`Check` + `Watch`)
    /// and `GET /healthz`.
    pub fn mount_health(mut self, checker: HealthChecker) -> Self {
        self.health = Some(HealthService::new(checker));
        self
    }

    /// Mounts a typed Connect unary procedure (supports both `application/proto`
    /// and `application/json`).
    pub fn unary<Req, Resp, F, Fut>(
        mut self,
        procedure: impl Into<String>,
        handler: F,
    ) -> Self
    where
        Req: Message + Default + DeserializeOwned + Send + 'static,
        Resp: Message + Serialize + Send + 'static,
        F: Fn(Request<Req>) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<Resp, RpcError>> + Send + 'static,
    {
        let handler = Arc::new(handler);
        let route: RouteHandler = Arc::new(move |req: Request<Bytes>, max_size: usize| {
            let handler = Arc::clone(&handler);
            Box::pin(async move {
                if req.method() != Method::POST {
                    return RpcError::invalid_argument("Connect RPC requires HTTP POST")
                        .into_http_response();
                }
                let ct = req
                    .headers()
                    .get(header::CONTENT_TYPE)
                    .and_then(|v| v.to_str().ok());
                let negotiated = match NegotiatedContentType::parse(ct) {
                    Ok(n) if n.mode == StreamMode::Unary => n,
                    Ok(_) => {
                        return RpcError::invalid_argument(
                            "unary procedure requires unary Content-Type",
                        )
                        .into_http_response();
                    }
                    Err(err) => return err.into_http_response(),
                };

                let (parts, body) = req.into_parts();
                let decoded: Req = match decode_message(&body, negotiated.format, max_size) {
                    Ok(m) => m,
                    Err(err) => return err.into_http_response(),
                };
                let typed_req = Request::from_parts(parts, decoded);
                match handler(typed_req).await {
                    Ok(resp_msg) => {
                        match encode_message(&resp_msg, negotiated.format, max_size) {
                            Ok(bytes) => Response::builder()
                                .status(StatusCode::OK)
                                .header(header::CONTENT_TYPE, negotiated.header_value())
                                .body(Full::new(bytes))
                                .expect("static unary response builder"),
                            Err(err) => err.into_http_response(),
                        }
                    }
                    Err(err) => err.into_http_response(),
                }
            })
        });
        self.routes.insert(procedure.into(), route);
        self
    }

    /// Mounts a typed Connect server-streaming procedure (supports both
    /// `application/connect+proto` and `application/connect+json`).
    pub fn server_stream<Req, Resp, F, Fut>(
        mut self,
        procedure: impl Into<String>,
        handler: F,
    ) -> Self
    where
        Req: Message + Default + DeserializeOwned + Send + 'static,
        Resp: Message + Serialize + Send + 'static,
        F: Fn(Request<Req>) -> Fut + Send + Sync + 'static,
        Fut: Future<Output = Result<Vec<Resp>, RpcError>> + Send + 'static,
    {
        let handler = Arc::new(handler);
        let route: RouteHandler = Arc::new(move |req: Request<Bytes>, max_size: usize| {
            let handler = Arc::clone(&handler);
            Box::pin(async move {
                if req.method() != Method::POST {
                    return RpcError::invalid_argument("Connect RPC requires HTTP POST")
                        .into_http_response();
                }
                let ct = req
                    .headers()
                    .get(header::CONTENT_TYPE)
                    .and_then(|v| v.to_str().ok());
                let negotiated = match NegotiatedContentType::parse(ct) {
                    Ok(n) if n.mode == StreamMode::Streaming => n,
                    Ok(_) => {
                        return RpcError::invalid_argument(
                            "streaming procedure requires Connect streaming Content-Type",
                        )
                        .into_http_response();
                    }
                    Err(err) => return err.into_http_response(),
                };

                let (parts, body) = req.into_parts();
                let frames = match Envelope::decode_all(&body, max_size) {
                    Ok(f) => f,
                    Err(err) => return err.into_http_response(),
                };
                if frames.len() != 1 || frames[0].is_end_stream() {
                    return RpcError::invalid_argument(
                        "server-streaming request must contain exactly one data envelope",
                    )
                    .into_http_response();
                }
                let decoded: Req =
                    match decode_message(&frames[0].payload, negotiated.format, max_size) {
                        Ok(m) => m,
                        Err(err) => return err.into_http_response(),
                    };

                let typed_req = Request::from_parts(parts, decoded);
                let mut out_envelopes = Vec::new();
                match handler(typed_req).await {
                    Ok(items) => {
                        for item in items {
                            match encode_message(&item, negotiated.format, max_size) {
                                Ok(bytes) => out_envelopes.push(Envelope::data(bytes)),
                                Err(err) => {
                                    out_envelopes.push(Envelope::end_stream(Some(&err)));
                                    break;
                                }
                            }
                        }
                        if !out_envelopes.last().is_some_and(Envelope::is_end_stream) {
                            out_envelopes.push(Envelope::end_stream(None));
                        }
                    }
                    Err(err) => {
                        out_envelopes.push(Envelope::end_stream(Some(&err)));
                    }
                }

                match Envelope::encode_all(&out_envelopes, max_size) {
                    Ok(bytes) => Response::builder()
                        .status(StatusCode::OK)
                        .header(header::CONTENT_TYPE, negotiated.header_value())
                        .body(Full::new(bytes))
                        .expect("static stream response builder"),
                    Err(err) => err.into_http_response(),
                }
            })
        });
        self.routes.insert(procedure.into(), route);
        self
    }

    /// Mounts a raw Tower [`Service`] at `path`.
    pub fn mount_service<S>(mut self, path: impl Into<String>, service: S) -> Self
    where
        S: Service<Request<Bytes>, Response = Response<Full<Bytes>>, Error = Infallible>
            + Clone
            + Send
            + Sync
            + 'static,
        S::Future: Send + 'static,
    {
        let route: RouteHandler = Arc::new(move |req: Request<Bytes>, _max_size: usize| {
            let mut svc = service.clone();
            Box::pin(async move {
                match svc.ready().await {
                    Ok(ready) => match ready.call(req).await {
                        Ok(resp) => resp,
                        Err(infallible) => match infallible {},
                    },
                    Err(infallible) => match infallible {},
                }
            })
        });
        self.routes.insert(path.into(), route);
        self
    }
}

impl Service<Request<Bytes>> for ServiceRouter {
    type Response = Response<Full<Bytes>>;
    type Error = Infallible;
    type Future = BoxFuture<Result<Self::Response, Self::Error>>;

    fn poll_ready(&mut self, _cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, req: Request<Bytes>) -> Self::Future {
        let path = req.uri().path().to_string();
        let max_size = self.max_message_size;

        if let Some(health) = &self.health {
            if path == HEALTHZ_PATH && req.method() == Method::GET {
                let resp = health.handle_healthz();
                return Box::pin(async move { Ok(resp) });
            }
            if path == HEALTH_CHECK_PROCEDURE {
                let health = health.clone();
                return Box::pin(async move {
                    if req.method() != Method::POST {
                        return Ok(
                            RpcError::invalid_argument("Connect RPC requires HTTP POST")
                                .into_http_response(),
                        );
                    }
                    let ct = req
                        .headers()
                        .get(header::CONTENT_TYPE)
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    Ok(health.handle_check_http(ct.as_deref(), req.body(), max_size))
                });
            }
            if path == HEALTH_WATCH_PROCEDURE {
                let health = health.clone();
                let window = self.health_watch_window;
                return Box::pin(async move {
                    if req.method() != Method::POST {
                        return Ok(
                            RpcError::invalid_argument("Connect RPC requires HTTP POST")
                                .into_http_response(),
                        );
                    }
                    let ct = req
                        .headers()
                        .get(header::CONTENT_TYPE)
                        .and_then(|v| v.to_str().ok())
                        .map(str::to_owned);
                    Ok(health
                        .handle_watch_http(ct.as_deref(), req.body(), max_size, window)
                        .await)
                });
            }
        }

        if let Some(handler) = self.routes.get(&path).cloned() {
            return Box::pin(async move { Ok(handler(req, max_size).await) });
        }

        Box::pin(async move {
            Ok(
                RpcError::unimplemented(format!("procedure not implemented: {path}"))
                    .into_http_response(),
            )
        })
    }
}
