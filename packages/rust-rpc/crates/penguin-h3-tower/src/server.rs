// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! HTTP/3 server bridging QUIC connections (`quinn` + `h3`) into Tower services.

use std::fmt;
use std::future::Future;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use bytes::{Buf, Bytes, BytesMut};
use http::{Request, Response, StatusCode};
use http_body::Body;
use http_body_util::BodyExt;
use quinn::crypto::rustls::QuicServerConfig;
use rustls::pki_types::CertificateDer;
use tower::{Service, ServiceExt};
use tracing::{debug, warn};

use crate::error::H3Error;
use crate::tls::{PeerIdentity, TlsConfig};

/// Default maximum request body size (4 MiB).
pub const DEFAULT_MAX_REQUEST_BODY_BYTES: usize = 4 * 1024 * 1024;

/// Default maximum response body size (4 MiB).
pub const DEFAULT_MAX_RESPONSE_BODY_BYTES: usize = 4 * 1024 * 1024;

/// Default maximum concurrent bidirectional QUIC streams per connection.
pub const DEFAULT_MAX_CONCURRENT_STREAMS: u32 = 256;

/// Default QUIC connection idle timeout.
pub const DEFAULT_IDLE_TIMEOUT: Duration = Duration::from_secs(30);

/// Configuration for [`H3Server`].
#[derive(Debug)]
pub struct ServerConfig {
    /// TLS 1.3 configuration (redacted in `Debug`).
    pub tls: TlsConfig,
    /// Maximum allowed request body size in bytes.
    pub max_request_body_bytes: usize,
    /// Maximum allowed response body size in bytes.
    pub max_response_body_bytes: usize,
    /// Maximum concurrent bidirectional streams per connection.
    pub max_concurrent_streams: u32,
    /// Connection idle timeout.
    pub idle_timeout: Duration,
}

impl ServerConfig {
    /// Creates a server configuration with secure defaults.
    pub fn new(tls: TlsConfig) -> Self {
        Self {
            tls,
            max_request_body_bytes: DEFAULT_MAX_REQUEST_BODY_BYTES,
            max_response_body_bytes: DEFAULT_MAX_RESPONSE_BODY_BYTES,
            max_concurrent_streams: DEFAULT_MAX_CONCURRENT_STREAMS,
            idle_timeout: DEFAULT_IDLE_TIMEOUT,
        }
    }

    /// Sets the maximum request body size in bytes.
    pub fn with_max_request_body_bytes(mut self, max_bytes: usize) -> Self {
        self.max_request_body_bytes = max_bytes;
        self
    }

    /// Sets the maximum response body size in bytes.
    pub fn with_max_response_body_bytes(mut self, max_bytes: usize) -> Self {
        self.max_response_body_bytes = max_bytes;
        self
    }

    /// Sets the maximum concurrent bidirectional streams per connection.
    pub fn with_max_concurrent_streams(mut self, max_streams: u32) -> Self {
        self.max_concurrent_streams = max_streams;
        self
    }

    /// Sets the connection idle timeout.
    pub fn with_idle_timeout(mut self, timeout: Duration) -> Self {
        self.idle_timeout = timeout;
        self
    }
}

/// HTTP/3 server that dispatches incoming requests to a Tower [`Service`].
pub struct H3Server {
    endpoint: quinn::Endpoint,
    max_request_body_bytes: usize,
    max_response_body_bytes: usize,
}

impl fmt::Debug for H3Server {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("H3Server")
            .field("local_addr", &self.endpoint.local_addr().ok())
            .field("max_request_body_bytes", &self.max_request_body_bytes)
            .field("max_response_body_bytes", &self.max_response_body_bytes)
            .finish()
    }
}

impl H3Server {
    /// Binds a new HTTP/3 server on `addr` using the supplied [`ServerConfig`].
    pub fn bind(addr: SocketAddr, config: ServerConfig) -> Result<Self, H3Error> {
        if config.max_request_body_bytes == 0 || config.max_response_body_bytes == 0 {
            return Err(H3Error::InvalidConfig(
                "body size limits must be greater than zero".to_string(),
            ));
        }

        let rustls_cfg = config.tls.build_server_config()?;
        let quic_crypto =
            QuicServerConfig::try_from(rustls_cfg).map_err(|e| H3Error::Tls(e.to_string()))?;

        let mut quinn_server_cfg = quinn::ServerConfig::with_crypto(Arc::new(quic_crypto));
        let mut transport = quinn::TransportConfig::default();
        let idle = quinn::IdleTimeout::try_from(config.idle_timeout)
            .map_err(|e| H3Error::InvalidConfig(e.to_string()))?;
        transport.max_idle_timeout(Some(idle));
        transport.max_concurrent_bidi_streams(quinn::VarInt::from_u32(
            config.max_concurrent_streams,
        ));
        quinn_server_cfg.transport_config(Arc::new(transport));

        let endpoint = quinn::Endpoint::server(quinn_server_cfg, addr)?;
        Ok(Self {
            endpoint,
            max_request_body_bytes: config.max_request_body_bytes,
            max_response_body_bytes: config.max_response_body_bytes,
        })
    }

    /// Returns the local UDP socket address the server is bound to.
    pub fn local_addr(&self) -> Result<SocketAddr, H3Error> {
        self.endpoint.local_addr().map_err(H3Error::from)
    }

    /// Serves incoming HTTP/3 connections until `shutdown` resolves.
    ///
    /// On shutdown, the server stops accepting new connections, closes the QUIC
    /// endpoint cleanly, and waits briefly for in-flight requests to drain.
    pub async fn serve<S, B, E>(
        self,
        service: S,
        shutdown: impl Future<Output = ()>,
    ) -> Result<(), H3Error>
    where
        S: Service<Request<Bytes>, Response = Response<B>, Error = E> + Clone + Send + 'static,
        S::Future: Send + 'static,
        B: Body<Data = Bytes> + Unpin + Send + 'static,
        B::Error: fmt::Display,
        E: fmt::Display + Send + 'static,
    {
        tokio::pin!(shutdown);
        let max_req = self.max_request_body_bytes;
        let max_resp = self.max_response_body_bytes;

        loop {
            tokio::select! {
                _ = &mut shutdown => {
                    debug!("h3 server received shutdown signal");
                    break;
                }
                incoming = self.endpoint.accept() => {
                    let Some(incoming) = incoming else {
                        break;
                    };
                    let svc = service.clone();
                    tokio::spawn(async move {
                        match incoming.await {
                            Ok(conn) => {
                                handle_connection(conn, svc, max_req, max_resp).await;
                            }
                            Err(err) => {
                                debug!("quic handshake failed: {err}");
                            }
                        }
                    });
                }
            }
        }

        self.endpoint.close(0u32.into(), b"shutdown");
        let _ = tokio::time::timeout(Duration::from_secs(5), self.endpoint.wait_idle()).await;
        Ok(())
    }
}

fn extract_peer_identity(conn: &quinn::Connection) -> Option<PeerIdentity> {
    let any = conn.peer_identity()?;
    let certs = any.downcast::<Vec<CertificateDer<'static>>>().ok()?;
    if certs.is_empty() {
        return None;
    }
    Some(PeerIdentity::new(*certs))
}

async fn handle_connection<S, B, E>(
    conn: quinn::Connection,
    service: S,
    max_req_bytes: usize,
    max_resp_bytes: usize,
) where
    S: Service<Request<Bytes>, Response = Response<B>, Error = E> + Clone + Send + 'static,
    S::Future: Send + 'static,
    B: Body<Data = Bytes> + Unpin + Send + 'static,
    B::Error: fmt::Display,
    E: fmt::Display + Send + 'static,
{
    let peer_identity = extract_peer_identity(&conn);
    let mut h3_conn: h3::server::Connection<h3_quinn::Connection, Bytes> =
        match h3::server::Connection::new(h3_quinn::Connection::new(conn)).await {
            Ok(c) => c,
            Err(err) => {
                debug!("h3 connection setup failed: {err}");
                return;
            }
        };

    loop {
        match h3_conn.accept().await {
            Ok(Some(resolver)) => {
                let svc = service.clone();
                let peer = peer_identity.clone();
                tokio::spawn(async move {
                    handle_request(resolver, svc, peer, max_req_bytes, max_resp_bytes).await;
                });
            }
            Ok(None) => break,
            Err(err) => {
                debug!("h3 connection closed: {err}");
                break;
            }
        }
    }
}

async fn handle_request<S, B, E>(
    resolver: h3::server::RequestResolver<h3_quinn::Connection, Bytes>,
    mut service: S,
    peer_identity: Option<PeerIdentity>,
    max_req_bytes: usize,
    max_resp_bytes: usize,
) where
    S: Service<Request<Bytes>, Response = Response<B>, Error = E>,
    B: Body<Data = Bytes> + Unpin,
    B::Error: fmt::Display,
    E: fmt::Display,
{
    let (req_head, mut stream) = match resolver.resolve_request().await {
        Ok(pair) => pair,
        Err(err) => {
            debug!("failed to resolve h3 request: {err}");
            return;
        }
    };

    let mut body_buf = BytesMut::new();
    while let Some(mut chunk) = match stream.recv_data().await {
        Ok(c) => c,
        Err(err) => {
            debug!("failed reading h3 request body: {err}");
            return;
        }
    } {
        let remaining = chunk.remaining();
        if body_buf.len().saturating_add(remaining) > max_req_bytes {
            warn!(
                limit = max_req_bytes,
                "rejecting oversized h3 request body"
            );
            let resp = Response::builder()
                .status(StatusCode::PAYLOAD_TOO_LARGE)
                .body(())
                .expect("static response builder");
            let _ = stream.send_response(resp).await;
            let _ = stream.finish().await;
            return;
        }
        body_buf.extend_from_slice(&chunk.copy_to_bytes(remaining));
    }

    let (parts, ()) = req_head.into_parts();
    let mut request = Request::from_parts(parts, body_buf.freeze());
    if let Some(peer) = peer_identity {
        request.extensions_mut().insert(peer);
    }

    let response = match service.ready().await {
        Ok(ready_svc) => match ready_svc.call(request).await {
            Ok(resp) => resp,
            Err(err) => {
                warn!("tower service returned error: {err}");
                let resp = Response::builder()
                    .status(StatusCode::INTERNAL_SERVER_ERROR)
                    .body(())
                    .expect("static response builder");
                let _ = stream.send_response(resp).await;
                let _ = stream.finish().await;
                return;
            }
        },
        Err(err) => {
            warn!("tower service readiness error: {err}");
            let resp = Response::builder()
                .status(StatusCode::SERVICE_UNAVAILABLE)
                .body(())
                .expect("static response builder");
            let _ = stream.send_response(resp).await;
            let _ = stream.finish().await;
            return;
        }
    };

    let (resp_parts, mut resp_body) = response.into_parts();
    let resp_head = Response::from_parts(resp_parts, ());
    if let Err(err) = stream.send_response(resp_head).await {
        debug!("failed sending h3 response headers: {err}");
        return;
    }

    let mut sent_bytes: usize = 0;
    while let Some(frame_res) = resp_body.frame().await {
        match frame_res {
            Ok(frame) => {
                if let Ok(data) = frame.into_data() {
                    if data.is_empty() {
                        continue;
                    }
                    if sent_bytes.saturating_add(data.len()) > max_resp_bytes {
                        warn!(
                            limit = max_resp_bytes,
                            "h3 response body exceeded max_response_body_bytes; aborting stream"
                        );
                        stream.stop_stream(h3::error::Code::H3_MESSAGE_ERROR);
                        return;
                    }
                    sent_bytes += data.len();
                    if let Err(err) = stream.send_data(data).await {
                        debug!("failed sending h3 response chunk: {err}");
                        return;
                    }
                }
            }
            Err(err) => {
                warn!("error polling response body: {err}");
                stream.stop_stream(h3::error::Code::H3_INTERNAL_ERROR);
                return;
            }
        }
    }

    let _ = stream.finish().await;
}
