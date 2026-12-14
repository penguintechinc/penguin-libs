// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! HTTP/3 client and Tower [`Service`] bridge over QUIC (`quinn` + `h3`).

use std::fmt;
use std::future::Future;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll};
use std::time::Duration;

use bytes::{Buf, Bytes, BytesMut};
use http::{Request, Response};
use quinn::crypto::rustls::QuicClientConfig;
use tower::Service;

use crate::error::H3Error;
use crate::server::{DEFAULT_IDLE_TIMEOUT, DEFAULT_MAX_RESPONSE_BODY_BYTES};
use crate::tls::ClientTlsConfig;

/// Configuration for [`H3Client`].
#[derive(Debug)]
pub struct ClientConfig {
    /// Client TLS 1.3 configuration (redacted in `Debug`).
    pub tls: ClientTlsConfig,
    /// Maximum allowed response body size in bytes.
    pub max_response_body_bytes: usize,
    /// QUIC connection idle timeout.
    pub idle_timeout: Duration,
    /// Local UDP bind address (defaults to `0.0.0.0:0`).
    pub bind_addr: SocketAddr,
}

impl ClientConfig {
    /// Creates a client configuration with secure defaults.
    pub fn new(tls: ClientTlsConfig) -> Self {
        Self {
            tls,
            max_response_body_bytes: DEFAULT_MAX_RESPONSE_BODY_BYTES,
            idle_timeout: DEFAULT_IDLE_TIMEOUT,
            bind_addr: SocketAddr::new(IpAddr::V4(Ipv4Addr::UNSPECIFIED), 0),
        }
    }

    /// Sets the maximum response body size in bytes.
    pub fn with_max_response_body_bytes(mut self, max_bytes: usize) -> Self {
        self.max_response_body_bytes = max_bytes;
        self
    }

    /// Sets the connection idle timeout.
    pub fn with_idle_timeout(mut self, timeout: Duration) -> Self {
        self.idle_timeout = timeout;
        self
    }

    /// Sets the local UDP bind address for outbound sockets.
    pub fn with_bind_addr(mut self, addr: SocketAddr) -> Self {
        self.bind_addr = addr;
        self
    }
}

/// HTTP/3 client capable of sending requests directly or via a Tower service.
#[derive(Clone)]
pub struct H3Client {
    endpoint: quinn::Endpoint,
    max_response_body_bytes: usize,
}

impl fmt::Debug for H3Client {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("H3Client")
            .field("local_addr", &self.endpoint.local_addr().ok())
            .field("max_response_body_bytes", &self.max_response_body_bytes)
            .finish()
    }
}

impl H3Client {
    /// Creates a new HTTP/3 client bound to `config.bind_addr`.
    pub fn new(config: ClientConfig) -> Result<Self, H3Error> {
        if config.max_response_body_bytes == 0 {
            return Err(H3Error::InvalidConfig(
                "max_response_body_bytes must be greater than zero".to_string(),
            ));
        }

        let rustls_cfg = config.tls.build_client_config()?;
        let quic_crypto =
            QuicClientConfig::try_from(rustls_cfg).map_err(|e| H3Error::Tls(e.to_string()))?;

        let mut quinn_client_cfg = quinn::ClientConfig::new(Arc::new(quic_crypto));
        let mut transport = quinn::TransportConfig::default();
        let idle = quinn::IdleTimeout::try_from(config.idle_timeout)
            .map_err(|e| H3Error::InvalidConfig(e.to_string()))?;
        transport.max_idle_timeout(Some(idle));
        quinn_client_cfg.transport_config(Arc::new(transport));

        let mut endpoint = quinn::Endpoint::client(config.bind_addr)?;
        endpoint.set_default_client_config(quinn_client_cfg);

        Ok(Self {
            endpoint,
            max_response_body_bytes: config.max_response_body_bytes,
        })
    }

    /// Sends a single HTTP/3 request to `addr` (verifying `server_name` via TLS)
    /// and collects the response body up to `max_response_body_bytes`.
    pub async fn send(
        &self,
        addr: SocketAddr,
        server_name: &str,
        req: Request<Bytes>,
    ) -> Result<Response<Bytes>, H3Error> {
        let conn = self
            .endpoint
            .connect(addr, server_name)
            .map_err(|e| H3Error::Quic(e.to_string()))?
            .await
            .map_err(|e| H3Error::Quic(e.to_string()))?;

        let (mut driver, mut send_request) =
            h3::client::new(h3_quinn::Connection::new(conn.clone()))
                .await
                .map_err(|e| H3Error::Http3(e.to_string()))?;

        let driver_handle = tokio::spawn(async move {
            let _ = std::future::poll_fn(|cx| driver.poll_close(cx)).await;
        });

        let (parts, body) = req.into_parts();
        let req_head = Request::from_parts(parts, ());
        let mut stream = send_request
            .send_request(req_head)
            .await
            .map_err(|e| H3Error::Http3(e.to_string()))?;

        if !body.is_empty() {
            stream
                .send_data(body)
                .await
                .map_err(|e| H3Error::Http3(e.to_string()))?;
        }
        stream
            .finish()
            .await
            .map_err(|e| H3Error::Http3(e.to_string()))?;

        let resp_head = stream
            .recv_response()
            .await
            .map_err(|e| H3Error::Http3(e.to_string()))?;

        let mut resp_buf = BytesMut::new();
        while let Some(mut chunk) = stream
            .recv_data()
            .await
            .map_err(|e| H3Error::Http3(e.to_string()))?
        {
            let remaining = chunk.remaining();
            if resp_buf.len().saturating_add(remaining) > self.max_response_body_bytes {
                conn.close(0u32.into(), b"response too large");
                driver_handle.abort();
                return Err(H3Error::BodyTooLarge {
                    limit: self.max_response_body_bytes,
                });
            }
            resp_buf.extend_from_slice(&chunk.copy_to_bytes(remaining));
        }

        conn.close(0u32.into(), b"done");
        driver_handle.abort();

        let (resp_parts, ()) = resp_head.into_parts();
        Ok(Response::from_parts(resp_parts, resp_buf.freeze()))
    }

    /// Creates a Tower [`Service`] targeting a fixed `(addr, server_name)`.
    pub fn service(&self, addr: SocketAddr, server_name: impl Into<String>) -> H3ClientService {
        H3ClientService {
            client: self.clone(),
            addr,
            server_name: server_name.into(),
        }
    }

    /// Closes the underlying QUIC client endpoint.
    pub fn close(&self) {
        self.endpoint.close(0u32.into(), b"client closed");
    }
}

/// Tower [`Service`] wrapper around [`H3Client`] bound to a single target.
#[derive(Clone, Debug)]
pub struct H3ClientService {
    client: H3Client,
    addr: SocketAddr,
    server_name: String,
}

impl Service<Request<Bytes>> for H3ClientService {
    type Response = Response<Bytes>;
    type Error = H3Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>> + Send>>;

    fn poll_ready(&mut self, _cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, req: Request<Bytes>) -> Self::Future {
        let client = self.client.clone();
        let addr = self.addr;
        let server_name = self.server_name.clone();
        Box::pin(async move { client.send(addr, &server_name, req).await })
    }
}
