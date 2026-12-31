// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! HTTP/3 + QUIC (`quinn` + `h3` + `h3-quinn`) Tower [`tower::Service`] bridge.
//!
//! Enforces TLS 1.3 only, disables 0-RTT early data, supports optional mTLS
//! client certificate verification, bounds request and response body sizes, and
//! redacts private key material from `Debug` output.

#![forbid(unsafe_code)]
#![deny(missing_docs)]

pub mod client;
pub mod error;
pub mod server;
pub mod tls;

pub use client::{ClientConfig, H3Client, H3ClientService};
pub use error::H3Error;
pub use server::{
    H3Server, ServerConfig, DEFAULT_IDLE_TIMEOUT, DEFAULT_MAX_CONCURRENT_STREAMS,
    DEFAULT_MAX_REQUEST_BODY_BYTES, DEFAULT_MAX_RESPONSE_BODY_BYTES,
};
pub use tls::{ClientTlsConfig, PeerIdentity, TlsConfig, ALPN_H3};

/// Crate version, sourced from Cargo.toml.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    use std::convert::Infallible;
    use std::net::{IpAddr, Ipv4Addr, SocketAddr};
    use std::time::Duration;

    use bytes::Bytes;
    use http::{Method, Request, Response, StatusCode};
    use http_body_util::Full;
    use rustls::pki_types::{CertificateDer, PrivateKeyDer};
    use tokio::sync::oneshot;
    use tower::{service_fn, Service, ServiceExt};

    use super::*;

    struct TestPki {
        ca_cert: CertificateDer<'static>,
        server_cert: CertificateDer<'static>,
        server_key: PrivateKeyDer<'static>,
        client_cert: CertificateDer<'static>,
        client_key: PrivateKeyDer<'static>,
    }

    fn generate_test_pki() -> TestPki {
        let mut ca_params = rcgen::CertificateParams::new(Vec::<String>::new()).unwrap();
        ca_params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Unconstrained);
        let ca_key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P384_SHA384).unwrap();
        let ca_cert = ca_params.self_signed(&ca_key).unwrap();

        let server_params = rcgen::CertificateParams::new(vec!["localhost".to_string()]).unwrap();
        let server_key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P384_SHA384).unwrap();
        let server_cert = server_params
            .signed_by(&server_key, &ca_cert, &ca_key)
            .unwrap();

        let client_params =
            rcgen::CertificateParams::new(vec!["client.localhost".to_string()]).unwrap();
        let client_key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P384_SHA384).unwrap();
        let client_cert = client_params
            .signed_by(&client_key, &ca_cert, &ca_key)
            .unwrap();

        TestPki {
            ca_cert: ca_cert.der().clone(),
            server_cert: server_cert.der().clone(),
            server_key: PrivateKeyDer::try_from(server_key.serialize_der()).unwrap(),
            client_cert: client_cert.der().clone(),
            client_key: PrivateKeyDer::try_from(client_key.serialize_der()).unwrap(),
        }
    }

    #[test]
    fn version_matches_workspace() {
        assert_eq!(VERSION, "0.1.0");
    }

    #[test]
    fn aws_lc_rs_prefers_x25519mlkem768_kx_group() {
        assert_eq!(
            rustls::crypto::aws_lc_rs::default_provider().kx_groups[0].name(),
            rustls::NamedGroup::X25519MLKEM768
        );
    }

    #[test]
    fn tls_config_enforces_tls13_no_0rtt_and_redacted_debug() {
        let pki = generate_test_pki();
        let tls = TlsConfig::new(vec![pki.server_cert.clone()], pki.server_key.clone_key());
        let dbg = format!("{tls:?}");
        assert!(dbg.contains("[REDACTED]"));
        assert!(dbg.contains("tls_version: \"1.3\""));
        assert!(dbg.contains("zero_rtt: false"));
        assert!(!tls.mtls_enabled());

        let rustls_cfg = tls.build_server_config().unwrap();
        assert_eq!(rustls_cfg.alpn_protocols, vec![ALPN_H3.to_vec()]);
        assert_eq!(rustls_cfg.max_early_data_size, 0);

        let client_tls = ClientTlsConfig::new(vec![pki.ca_cert.clone()])
            .with_client_identity(vec![pki.client_cert.clone()], pki.client_key.clone_key());
        let client_dbg = format!("{client_tls:?}");
        assert!(client_dbg.contains("[REDACTED]"));
        assert!(client_dbg.contains("zero_rtt: false"));
        assert!(client_tls.has_client_identity());

        let client_rustls = client_tls.build_client_config().unwrap();
        assert_eq!(client_rustls.alpn_protocols, vec![ALPN_H3.to_vec()]);
        assert!(!client_rustls.enable_early_data);
    }

    #[test]
    fn tls_config_rejects_empty_certs_and_ca() {
        let pki = generate_test_pki();
        let empty_server = TlsConfig::new(vec![], pki.server_key.clone_key());
        assert!(matches!(
            empty_server.build_server_config(),
            Err(H3Error::InvalidConfig(_))
        ));

        let empty_mtls = TlsConfig::new(vec![pki.server_cert.clone()], pki.server_key.clone_key())
            .with_client_ca(vec![]);
        assert!(matches!(
            empty_mtls.build_server_config(),
            Err(H3Error::InvalidConfig(_))
        ));

        let empty_client_roots = ClientTlsConfig::new(vec![]);
        assert!(matches!(
            empty_client_roots.build_client_config(),
            Err(H3Error::InvalidConfig(_))
        ));

        let empty_client_cert = ClientTlsConfig::new(vec![pki.ca_cert.clone()])
            .with_client_identity(vec![], pki.client_key.clone_key());
        assert!(matches!(
            empty_client_cert.build_client_config(),
            Err(H3Error::InvalidConfig(_))
        ));
    }

    #[test]
    fn peer_identity_debug_is_redacted() {
        let pki = generate_test_pki();
        let peer = PeerIdentity::new(vec![pki.client_cert]);
        assert!(peer.has_certs());
        assert_eq!(peer.certs().len(), 1);
        let dbg = format!("{peer:?}");
        assert!(dbg.contains("cert_count: 1"));
    }

    #[tokio::test]
    async fn loopback_h3_roundtrip_and_graceful_shutdown() {
        let pki = generate_test_pki();
        let server_tls = TlsConfig::new(vec![pki.server_cert], pki.server_key);
        let server_cfg = ServerConfig::new(server_tls)
            .with_max_request_body_bytes(1024)
            .with_max_response_body_bytes(1024)
            .with_max_concurrent_streams(64)
            .with_idle_timeout(Duration::from_secs(10));

        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0);
        let server = H3Server::bind(loopback, server_cfg).unwrap();
        let addr = server.local_addr().unwrap();
        assert!(format!("{server:?}").contains("H3Server"));

        let (tx, rx) = oneshot::channel::<()>();
        let svc = service_fn(|req: Request<Bytes>| async move {
            let path = req.uri().path().to_string();
            let body = req.into_body();
            let reply = format!("{path}:{}", String::from_utf8_lossy(&body));
            Ok::<_, Infallible>(
                Response::builder()
                    .status(StatusCode::OK)
                    .header("x-echo-path", path)
                    .body(Full::new(Bytes::from(reply)))
                    .unwrap(),
            )
        });

        let server_task = tokio::spawn(async move {
            server
                .serve(svc, async {
                    let _ = rx.await;
                })
                .await
                .unwrap();
        });

        let client_tls = ClientTlsConfig::new(vec![pki.ca_cert]);
        let client_cfg = ClientConfig::new(client_tls)
            .with_max_response_body_bytes(1024)
            .with_idle_timeout(Duration::from_secs(10))
            .with_bind_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0));
        let client = H3Client::new(client_cfg).unwrap();
        assert!(format!("{client:?}").contains("H3Client"));

        // Direct send
        let req = Request::builder()
            .method(Method::POST)
            .uri("https://localhost/echo")
            .body(Bytes::from_static(b"hello-h3"))
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.headers().get("x-echo-path").unwrap(), "/echo");
        assert_eq!(resp.body().as_ref(), b"/echo:hello-h3");

        // Tower H3ClientService
        let mut tower_client = client.service(addr, "localhost");
        let req2 = Request::builder()
            .method(Method::POST)
            .uri("https://localhost/tower")
            .body(Bytes::from_static(b"via-tower"))
            .unwrap();
        let resp2 = tower_client
            .ready()
            .await
            .unwrap()
            .call(req2)
            .await
            .unwrap();
        assert_eq!(resp2.status(), StatusCode::OK);
        assert_eq!(resp2.body().as_ref(), b"/tower:via-tower");

        // Oversized request body -> 413 Payload Too Large
        let big_req = Request::builder()
            .method(Method::POST)
            .uri("https://localhost/big")
            .body(Bytes::from(vec![b'x'; 2048]))
            .unwrap();
        let big_resp = client.send(addr, "localhost", big_req).await.unwrap();
        assert_eq!(big_resp.status(), StatusCode::PAYLOAD_TOO_LARGE);

        client.close();
        let _ = tx.send(());
        server_task.await.unwrap();
    }

    #[tokio::test]
    async fn loopback_mtls_accepts_valid_and_rejects_unauthenticated_client() {
        let pki = generate_test_pki();
        let server_tls = TlsConfig::new(vec![pki.server_cert], pki.server_key)
            .with_client_ca(vec![pki.ca_cert.clone()]);
        assert!(server_tls.mtls_enabled());

        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0);
        let server = H3Server::bind(loopback, ServerConfig::new(server_tls)).unwrap();
        let addr = server.local_addr().unwrap();

        let (tx, rx) = oneshot::channel::<()>();
        let svc = service_fn(|req: Request<Bytes>| async move {
            let has_peer = req.extensions().get::<PeerIdentity>().is_some();
            let status = if has_peer {
                StatusCode::OK
            } else {
                StatusCode::UNAUTHORIZED
            };
            Ok::<_, Infallible>(
                Response::builder()
                    .status(status)
                    .body(Full::new(Bytes::from_static(b"mtls-ok")))
                    .unwrap(),
            )
        });
        let server_task = tokio::spawn(async move {
            server
                .serve(svc, async {
                    let _ = rx.await;
                })
                .await
                .unwrap();
        });

        // Client WITH valid cert succeeds
        let good_tls = ClientTlsConfig::new(vec![pki.ca_cert.clone()])
            .with_client_identity(vec![pki.client_cert], pki.client_key);
        let good_client = H3Client::new(
            ClientConfig::new(good_tls)
                .with_bind_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0)),
        )
        .unwrap();
        let req = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/mtls")
            .body(Bytes::new())
            .unwrap();
        let resp = good_client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        good_client.close();

        // Client WITHOUT cert is rejected at TLS handshake
        let no_cert_tls = ClientTlsConfig::new(vec![pki.ca_cert]);
        let bad_client = H3Client::new(
            ClientConfig::new(no_cert_tls)
                .with_bind_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0)),
        )
        .unwrap();
        let req2 = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/mtls")
            .body(Bytes::new())
            .unwrap();
        assert!(bad_client.send(addr, "localhost", req2).await.is_err());
        bad_client.close();

        let _ = tx.send(());
        server_task.await.unwrap();
    }

    #[tokio::test]
    async fn client_enforces_max_response_body_bytes() {
        let pki = generate_test_pki();
        let server_tls = TlsConfig::new(vec![pki.server_cert], pki.server_key);
        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0);
        let server = H3Server::bind(loopback, ServerConfig::new(server_tls)).unwrap();
        let addr = server.local_addr().unwrap();

        let (tx, rx) = oneshot::channel::<()>();
        let svc = service_fn(|_req: Request<Bytes>| async move {
            Ok::<_, Infallible>(
                Response::builder()
                    .status(StatusCode::OK)
                    .body(Full::new(Bytes::from(vec![b'a'; 2048])))
                    .unwrap(),
            )
        });
        let server_task = tokio::spawn(async move {
            server
                .serve(svc, async {
                    let _ = rx.await;
                })
                .await
                .unwrap();
        });

        let client_tls = ClientTlsConfig::new(vec![pki.ca_cert]);
        let client = H3Client::new(
            ClientConfig::new(client_tls)
                .with_max_response_body_bytes(512)
                .with_bind_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0)),
        )
        .unwrap();
        let req = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/large")
            .body(Bytes::new())
            .unwrap();
        let err = client.send(addr, "localhost", req).await.unwrap_err();
        assert!(matches!(err, H3Error::BodyTooLarge { limit: 512 }));

        client.close();
        let _ = tx.send(());
        server_task.await.unwrap();
    }

    #[test]
    fn zero_body_limits_are_rejected() {
        let pki = generate_test_pki();
        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0);
        let server_cfg = ServerConfig::new(TlsConfig::new(vec![pki.server_cert], pki.server_key))
            .with_max_request_body_bytes(0);
        assert!(matches!(
            H3Server::bind(loopback, server_cfg),
            Err(H3Error::InvalidConfig(_))
        ));

        let client_cfg = ClientConfig::new(ClientTlsConfig::new(vec![pki.ca_cert]))
            .with_max_response_body_bytes(0);
        assert!(matches!(
            H3Client::new(client_cfg),
            Err(H3Error::InvalidConfig(_))
        ));
    }
}
