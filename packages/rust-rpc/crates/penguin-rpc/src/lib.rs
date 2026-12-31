// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Connect RPC protocol layer over Tower and [`penguin_h3_tower`].
//!
//! Provides typed Connect error codes, unary and server-streaming envelope
//! framing, protobuf (`prost`) and JSON (`serde_json`) codecs with Content-Type
//! negotiation, a zero-trust deny-by-default auth interceptor, built-in
//! `prpc.health.v1` Health service, and [`ServiceRouter`].

#![forbid(unsafe_code)]
#![deny(missing_docs)]

pub mod auth;
pub mod codec;
pub mod envelope;
pub mod error;
pub mod health;
pub mod router;

pub use auth::{AuthContext, AuthLayer, AuthPolicy, AuthService, Principal, PrincipalVerifier};
pub use codec::{
    decode_message, encode_message, CodecFormat, NegotiatedContentType, StreamMode,
    CONTENT_TYPE_CONNECT_JSON, CONTENT_TYPE_CONNECT_PROTO, CONTENT_TYPE_JSON, CONTENT_TYPE_PROTO,
};
pub use envelope::{
    EndStreamResponse, Envelope, DEFAULT_MAX_MESSAGE_SIZE, ENVELOPE_HEADER_LEN, FLAG_COMPRESSED,
    FLAG_END_STREAM, FLAG_UNCOMPRESSED,
};
pub use error::{Code, ErrorDetail, RpcError};
pub use health::{
    CheckRequest, CheckResponse, HealthChecker, HealthService, ServingStatus, HEALTHZ_PATH,
    HEALTH_CHECK_PROCEDURE, HEALTH_WATCH_PROCEDURE,
};
pub use penguin_h3_tower as h3_tower;
pub use router::ServiceRouter;

/// Crate version, sourced from Cargo.toml.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

#[cfg(test)]
mod tests {
    use std::convert::Infallible;
    use std::future::Future;
    use std::net::{IpAddr, Ipv4Addr, SocketAddr};
    use std::pin::Pin;
    use std::sync::Arc;
    use std::time::Duration;

    use bytes::Bytes;
    use http::{header, Method, Request, Response, StatusCode};
    use http_body_util::{BodyExt, Full};
    use penguin_h3_tower::{
        ClientConfig, ClientTlsConfig, H3Client, H3Server, ServerConfig, TlsConfig,
    };
    use rustls::pki_types::{CertificateDer, PrivateKeyDer};
    use serde::{Deserialize, Serialize};
    use tokio::sync::oneshot;
    use tower::{service_fn, Layer, Service, ServiceExt};

    use super::*;

    #[derive(Clone, PartialEq, Eq, prost::Message, Serialize, Deserialize)]
    struct EchoMessage {
        #[prost(string, tag = "1")]
        #[serde(default)]
        text: String,
    }

    struct StaticVerifier;

    impl PrincipalVerifier for StaticVerifier {
        fn verify<'a>(
            &'a self,
            ctx: &'a AuthContext<'a>,
        ) -> Pin<Box<dyn Future<Output = Result<Principal, RpcError>> + Send + 'a>> {
            Box::pin(async move {
                match ctx.bearer_token() {
                    Some("valid-admin") => Ok(Principal {
                        subject: "00000000-0000-0000-0000-000000000001".to_string(),
                        tenant: "tenant-a".to_string(),
                        scopes: vec!["*:read".to_string(), "echo:write".to_string()],
                        roles: vec!["admin".to_string()],
                        spiffe_id: None,
                    }),
                    Some("no-tenant") => Ok(Principal {
                        subject: "00000000-0000-0000-0000-000000000002".to_string(),
                        tenant: "   ".to_string(),
                        scopes: vec!["*".to_string()],
                        roles: vec![],
                        spiffe_id: None,
                    }),
                    Some("wrong-tenant") => Ok(Principal {
                        subject: "00000000-0000-0000-0000-000000000003".to_string(),
                        tenant: "tenant-b".to_string(),
                        scopes: vec!["*".to_string()],
                        roles: vec![],
                        spiffe_id: None,
                    }),
                    Some("viewer-only") => Ok(Principal {
                        subject: "00000000-0000-0000-0000-000000000004".to_string(),
                        tenant: "tenant-a".to_string(),
                        scopes: vec!["echo:read".to_string()],
                        roles: vec!["viewer".to_string()],
                        spiffe_id: None,
                    }),
                    _ => Err(RpcError::unauthenticated("missing or invalid bearer token")),
                }
            })
        }
    }

    fn generate_self_signed() -> (CertificateDer<'static>, PrivateKeyDer<'static>) {
        let params = rcgen::CertificateParams::new(vec!["localhost".to_string()]).unwrap();
        let key_pair = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P384_SHA384).unwrap();
        let cert = params.self_signed(&key_pair).unwrap();
        let der = cert.der().clone();
        let key = PrivateKeyDer::try_from(key_pair.serialize_der()).unwrap();
        (der, key)
    }

    async fn body_bytes(resp: Response<Full<Bytes>>) -> Bytes {
        resp.into_body().collect().await.unwrap().to_bytes()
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
    fn error_codes_roundtrip_and_http_status_mapping() {
        let codes = [
            (Code::Canceled, "canceled", StatusCode::REQUEST_TIMEOUT),
            (Code::Unknown, "unknown", StatusCode::INTERNAL_SERVER_ERROR),
            (
                Code::InvalidArgument,
                "invalid_argument",
                StatusCode::BAD_REQUEST,
            ),
            (
                Code::DeadlineExceeded,
                "deadline_exceeded",
                StatusCode::GATEWAY_TIMEOUT,
            ),
            (Code::NotFound, "not_found", StatusCode::NOT_FOUND),
            (Code::AlreadyExists, "already_exists", StatusCode::CONFLICT),
            (
                Code::PermissionDenied,
                "permission_denied",
                StatusCode::FORBIDDEN,
            ),
            (
                Code::ResourceExhausted,
                "resource_exhausted",
                StatusCode::TOO_MANY_REQUESTS,
            ),
            (
                Code::FailedPrecondition,
                "failed_precondition",
                StatusCode::PRECONDITION_FAILED,
            ),
            (Code::Aborted, "aborted", StatusCode::CONFLICT),
            (Code::OutOfRange, "out_of_range", StatusCode::BAD_REQUEST),
            (
                Code::Unimplemented,
                "unimplemented",
                StatusCode::NOT_IMPLEMENTED,
            ),
            (
                Code::Internal,
                "internal",
                StatusCode::INTERNAL_SERVER_ERROR,
            ),
            (
                Code::Unavailable,
                "unavailable",
                StatusCode::SERVICE_UNAVAILABLE,
            ),
            (
                Code::DataLoss,
                "data_loss",
                StatusCode::INTERNAL_SERVER_ERROR,
            ),
            (
                Code::Unauthenticated,
                "unauthenticated",
                StatusCode::UNAUTHORIZED,
            ),
        ];
        for (code, wire, status) in codes {
            assert_eq!(code.as_str(), wire);
            assert_eq!(code.to_string(), wire);
            assert_eq!(Code::from_wire_str(wire), Some(code));
            assert_eq!(code.http_status(), status);
        }
        assert_eq!(Code::from_wire_str("bogus"), None);

        let err = RpcError::permission_denied("denied").with_detail(ErrorDetail {
            r#type: "google.rpc.ErrorInfo".to_string(),
            value: "e30=".to_string(),
            debug: None,
        });
        assert!(err.to_string().contains("permission_denied"));
        let json = err.to_wire_json();
        let parsed = RpcError::from_wire_json(&json).unwrap();
        assert_eq!(parsed, err);
        assert!(RpcError::from_wire_json(b"not-json").is_err());

        let http_resp = err.into_http_response();
        assert_eq!(http_resp.status(), StatusCode::FORBIDDEN);
        assert_eq!(
            http_resp.headers().get(header::CONTENT_TYPE).unwrap(),
            "application/json"
        );
    }

    #[test]
    fn envelope_framing_roundtrip_and_fail_closed_checks() {
        let data = Envelope::data(Bytes::from_static(b"hello"));
        let end = Envelope::end_stream(None);
        assert!(!data.is_end_stream());
        assert!(!data.is_compressed());
        assert!(end.is_end_stream());
        assert_eq!(end.decode_end_stream().unwrap().error, None);
        assert!(data.decode_end_stream().is_err());

        let err_end = Envelope::end_stream(Some(&RpcError::not_found("missing")));
        let decoded_end = err_end.decode_end_stream().unwrap();
        assert_eq!(decoded_end.error.unwrap().code, Code::NotFound);

        let wire = Envelope::encode_all(&[data.clone(), end.clone()], 1024).unwrap();
        let frames = Envelope::decode_all(&wire, 1024).unwrap();
        assert_eq!(frames, vec![data, end]);

        // Truncated header
        assert_eq!(
            Envelope::decode_one(&[0, 0, 0], 1024).unwrap_err().code,
            Code::InvalidArgument
        );
        // Truncated payload
        assert_eq!(
            Envelope::decode_one(&[0, 0, 0, 0, 10, 1, 2], 1024)
                .unwrap_err()
                .code,
            Code::InvalidArgument
        );
        // Oversized payload rejected before reading
        assert_eq!(
            Envelope::decode_one(&[0, 0, 0, 1, 0, 1], 16)
                .unwrap_err()
                .code,
            Code::ResourceExhausted
        );
        // Compression flag rejected fail-closed
        assert_eq!(
            Envelope::decode_one(&[FLAG_COMPRESSED, 0, 0, 0, 0], 1024)
                .unwrap_err()
                .code,
            Code::Unimplemented
        );
        // Unknown flag bits rejected fail-closed
        assert_eq!(
            Envelope::decode_one(&[0x80, 0, 0, 0, 0], 1024)
                .unwrap_err()
                .code,
            Code::InvalidArgument
        );
        // Encode enforces max_message_size
        let huge = Envelope::data(Bytes::from(vec![0u8; 64]));
        assert_eq!(huge.encode(32).unwrap_err().code, Code::ResourceExhausted);
    }

    #[test]
    fn content_type_negotiation_and_codec_roundtrip() {
        let cases = [
            (
                "application/proto",
                StreamMode::Unary,
                CodecFormat::Proto,
                CONTENT_TYPE_PROTO,
            ),
            (
                "Application/JSON; charset=utf-8",
                StreamMode::Unary,
                CodecFormat::Json,
                CONTENT_TYPE_JSON,
            ),
            (
                "application/connect+proto",
                StreamMode::Streaming,
                CodecFormat::Proto,
                CONTENT_TYPE_CONNECT_PROTO,
            ),
            (
                "application/connect+json; charset=utf-8",
                StreamMode::Streaming,
                CodecFormat::Json,
                CONTENT_TYPE_CONNECT_JSON,
            ),
        ];
        for (raw, mode, format, canonical) in cases {
            let parsed = NegotiatedContentType::parse(Some(raw)).unwrap();
            assert_eq!(parsed.mode, mode);
            assert_eq!(parsed.format, format);
            assert_eq!(parsed.header_value(), canonical);
        }

        assert_eq!(
            NegotiatedContentType::parse(None).unwrap_err().code,
            Code::InvalidArgument
        );
        assert_eq!(
            NegotiatedContentType::parse(Some("text/plain"))
                .unwrap_err()
                .code,
            Code::InvalidArgument
        );

        let msg = EchoMessage {
            text: "penguin".to_string(),
        };
        for fmt in [CodecFormat::Proto, CodecFormat::Json] {
            let bytes = encode_message(&msg, fmt, 1024).unwrap();
            let back: EchoMessage = decode_message(&bytes, fmt, 1024).unwrap();
            assert_eq!(back, msg);
        }

        // Empty JSON decodes to default message
        let empty_json: EchoMessage = decode_message(b"", CodecFormat::Json, 1024).unwrap();
        assert_eq!(empty_json.text, "");

        // Size limit enforced on both encode and decode
        assert_eq!(
            encode_message(&msg, CodecFormat::Json, 2).unwrap_err().code,
            Code::ResourceExhausted
        );
        assert_eq!(
            decode_message::<EchoMessage>(b"1234567890", CodecFormat::Json, 4)
                .unwrap_err()
                .code,
            Code::ResourceExhausted
        );
    }

    #[tokio::test]
    async fn zero_trust_auth_policy_enforces_order_and_deny_by_default() {
        let policy = AuthPolicy::new()
            .with_verifier(Arc::new(StaticVerifier))
            .with_expected_tenant("tenant-a")
            .allow_public(HEALTH_CHECK_PROCEDURE)
            .require_scopes("/echo.v1.EchoService/Say", ["echo:write"]);

        assert!(format!("{policy:?}").contains("has_verifier: true"));

        let router = ServiceRouter::new()
            .mount_health(HealthChecker::new())
            .unary(
                "/echo.v1.EchoService/Say",
                |req: Request<EchoMessage>| async move {
                    let tenant = req.extensions().get::<Principal>().unwrap().tenant.clone();
                    Ok(EchoMessage {
                        text: format!("{}:{}", tenant, req.into_body().text),
                    })
                },
            );

        let mut svc = AuthLayer::new(policy).layer(router);

        // 1. Public health check passes without auth
        let health_req = Request::builder()
            .method(Method::POST)
            .uri(HEALTH_CHECK_PROCEDURE)
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(b"{}"))
            .unwrap();
        let resp = svc.ready().await.unwrap().call(health_req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);

        // 2. Unauthenticated call rejected with 401
        let unauth_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hi"}"#))
            .unwrap();
        let resp = svc.ready().await.unwrap().call(unauth_req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

        // 3. Missing tenant claim rejected with 403 (tenant-first)
        let no_tenant_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::AUTHORIZATION, "Bearer no-tenant")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hi"}"#))
            .unwrap();
        let resp = svc
            .ready()
            .await
            .unwrap()
            .call(no_tenant_req)
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);
        let err = RpcError::from_wire_json(&body_bytes(resp).await).unwrap();
        assert_eq!(err.code, Code::PermissionDenied);
        assert!(err.message.contains("tenant"));

        // 4. Tenant mismatch rejected with 403 even with wildcard scope
        let wrong_tenant_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::AUTHORIZATION, "Bearer wrong-tenant")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hi"}"#))
            .unwrap();
        let resp = svc
            .ready()
            .await
            .unwrap()
            .call(wrong_tenant_req)
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 5. Header tenant mismatch rejected with 403
        let header_mismatch_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::AUTHORIZATION, "Bearer valid-admin")
            .header(auth::TENANT_HEADER, "tenant-other")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hi"}"#))
            .unwrap();
        let resp = svc
            .ready()
            .await
            .unwrap()
            .call(header_mismatch_req)
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 6. Undeclared procedure denied by default (403)
        let undeclared_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Secret")
            .header(header::AUTHORIZATION, "Bearer valid-admin")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(b"{}"))
            .unwrap();
        let resp = svc
            .ready()
            .await
            .unwrap()
            .call(undeclared_req)
            .await
            .unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 7. Insufficient scope denied (403)
        let viewer_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::AUTHORIZATION, "Bearer viewer-only")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hi"}"#))
            .unwrap();
        let resp = svc.ready().await.unwrap().call(viewer_req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::FORBIDDEN);

        // 8. Valid principal + matching tenant + required scope succeeds (200)
        let ok_req = Request::builder()
            .method(Method::POST)
            .uri("/echo.v1.EchoService/Say")
            .header(header::AUTHORIZATION, "Bearer valid-admin")
            .header(auth::TENANT_HEADER, "tenant-a")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_JSON)
            .body(Bytes::from_static(br#"{"text":"hello"}"#))
            .unwrap();
        let resp = svc.ready().await.unwrap().call(ok_req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let decoded: EchoMessage =
            decode_message(&body_bytes(resp).await, CodecFormat::Json, 1024).unwrap();
        assert_eq!(decoded.text, "tenant-a:hello");

        // 9. Missing verifier fails closed with 401
        let no_verifier_policy = AuthPolicy::new().require_scopes("/a/b", ["a:read"]);
        let mut closed_svc = AuthLayer::new(no_verifier_policy).layer(ServiceRouter::new());
        let req = Request::builder()
            .method(Method::POST)
            .uri("/a/b")
            .body(Bytes::new())
            .unwrap();
        let resp = closed_svc.ready().await.unwrap().call(req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn loopback_h3_connect_unary_streaming_and_health_integration() {
        let (cert, key) = generate_self_signed();
        let server_tls = TlsConfig::new(vec![cert.clone()], key);
        let loopback = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0);
        let server = H3Server::bind(loopback, ServerConfig::new(server_tls)).unwrap();
        let addr = server.local_addr().unwrap();

        let checker = HealthChecker::new();
        checker.set_status("echo.v1.EchoService", ServingStatus::Serving);

        let router = ServiceRouter::new()
            .with_max_message_size(64 * 1024)
            .with_health_watch_window(Duration::from_millis(20))
            .mount_health(checker.clone())
            .unary(
                "/echo.v1.EchoService/Unary",
                |req: Request<EchoMessage>| async move {
                    Ok(EchoMessage {
                        text: format!("unary:{}", req.into_body().text),
                    })
                },
            )
            .server_stream(
                "/echo.v1.EchoService/Stream",
                |req: Request<EchoMessage>| async move {
                    let base = req.into_body().text;
                    Ok(vec![
                        EchoMessage {
                            text: format!("{base}-1"),
                        },
                        EchoMessage {
                            text: format!("{base}-2"),
                        },
                    ])
                },
            )
            .mount_service(
                "/custom/raw",
                service_fn(|_req: Request<Bytes>| async {
                    Ok::<_, Infallible>(
                        Response::builder()
                            .status(StatusCode::OK)
                            .body(Full::new(Bytes::from_static(b"raw-ok")))
                            .unwrap(),
                    )
                }),
            );

        let policy = AuthPolicy::new()
            .with_verifier(Arc::new(StaticVerifier))
            .allow_public(HEALTHZ_PATH)
            .allow_public(HEALTH_CHECK_PROCEDURE)
            .allow_public(HEALTH_WATCH_PROCEDURE)
            .allow_public("/custom/raw")
            .require_scopes("/echo.v1.EchoService/Unary", ["echo:write"])
            .require_scopes("/echo.v1.EchoService/Stream", ["echo:read"]);

        let service = AuthLayer::new(policy).layer(router);
        let (tx, rx) = oneshot::channel::<()>();
        let server_task = tokio::spawn(async move {
            server
                .serve(service, async {
                    let _ = rx.await;
                })
                .await
                .unwrap();
        });

        let client = H3Client::new(
            ClientConfig::new(ClientTlsConfig::new(vec![cert]))
                .with_bind_addr(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 0)),
        )
        .unwrap();

        // 1. GET /healthz
        let req = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/healthz")
            .body(Bytes::new())
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);

        // 2. Unary HealthService/Check over Protobuf
        let check_body = encode_message(
            &CheckRequest {
                service: "echo.v1.EchoService".to_string(),
            },
            CodecFormat::Proto,
            1024,
        )
        .unwrap();
        let req = Request::builder()
            .method(Method::POST)
            .uri(format!("https://localhost{HEALTH_CHECK_PROCEDURE}"))
            .header(header::CONTENT_TYPE, CONTENT_TYPE_PROTO)
            .body(check_body)
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let check_resp: CheckResponse =
            decode_message(resp.body(), CodecFormat::Proto, 1024).unwrap();
        assert_eq!(check_resp.serving_status(), ServingStatus::Serving);

        // 3. Server-streaming HealthService/Watch over Connect+JSON
        let watch_env = Envelope::data(
            encode_message(
                &CheckRequest {
                    service: String::new(),
                },
                CodecFormat::Json,
                1024,
            )
            .unwrap(),
        )
        .encode(1024)
        .unwrap();
        let req = Request::builder()
            .method(Method::POST)
            .uri(format!("https://localhost{HEALTH_WATCH_PROCEDURE}"))
            .header(header::CONTENT_TYPE, CONTENT_TYPE_CONNECT_JSON)
            .body(watch_env)
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let watch_frames = Envelope::decode_all(resp.body(), 1024).unwrap();
        assert_eq!(watch_frames.len(), 2);
        let first: CheckResponse =
            decode_message(&watch_frames[0].payload, CodecFormat::Json, 1024).unwrap();
        assert_eq!(first.serving_status(), ServingStatus::Serving);
        assert!(watch_frames[1].is_end_stream());
        assert_eq!(watch_frames[1].decode_end_stream().unwrap().error, None);

        // 4. Authenticated Unary RPC over Protobuf
        let unary_body = encode_message(
            &EchoMessage {
                text: "h3".to_string(),
            },
            CodecFormat::Proto,
            1024,
        )
        .unwrap();
        let req = Request::builder()
            .method(Method::POST)
            .uri("https://localhost/echo.v1.EchoService/Unary")
            .header(header::AUTHORIZATION, "Bearer valid-admin")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_PROTO)
            .body(unary_body)
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let unary_resp: EchoMessage =
            decode_message(resp.body(), CodecFormat::Proto, 1024).unwrap();
        assert_eq!(unary_resp.text, "unary:h3");

        // 5. Authenticated Server-Streaming RPC over Connect+Proto
        let stream_req_body = Envelope::data(
            encode_message(
                &EchoMessage {
                    text: "chunk".to_string(),
                },
                CodecFormat::Proto,
                1024,
            )
            .unwrap(),
        )
        .encode(1024)
        .unwrap();
        let req = Request::builder()
            .method(Method::POST)
            .uri("https://localhost/echo.v1.EchoService/Stream")
            .header(header::AUTHORIZATION, "Bearer valid-admin")
            .header(header::CONTENT_TYPE, CONTENT_TYPE_CONNECT_PROTO)
            .body(stream_req_body)
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        let stream_frames = Envelope::decode_all(resp.body(), 1024).unwrap();
        assert_eq!(stream_frames.len(), 3);
        let m1: EchoMessage =
            decode_message(&stream_frames[0].payload, CodecFormat::Proto, 1024).unwrap();
        let m2: EchoMessage =
            decode_message(&stream_frames[1].payload, CodecFormat::Proto, 1024).unwrap();
        assert_eq!(m1.text, "chunk-1");
        assert_eq!(m2.text, "chunk-2");
        assert!(stream_frames[2].is_end_stream());

        // 6. Mounted raw Tower service
        let req = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/custom/raw")
            .body(Bytes::new())
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK);
        assert_eq!(resp.body().as_ref(), b"raw-ok");

        // 7. Health transition to NotServing -> /healthz returns 503
        checker.set_status("", ServingStatus::NotServing);
        let req = Request::builder()
            .method(Method::GET)
            .uri("https://localhost/healthz")
            .body(Bytes::new())
            .unwrap();
        let resp = client.send(addr, "localhost", req).await.unwrap();
        assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE);

        client.close();
        let _ = tx.send(());
        server_task.await.unwrap();
    }
}
