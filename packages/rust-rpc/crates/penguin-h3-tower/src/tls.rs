// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Zero-trust TLS 1.3 configuration for HTTP/3 servers and clients.
//!
//! Enforces TLS 1.3 only, uses `aws-lc-rs` with hybrid `X25519MLKEM768`
//! preferred key exchange, disables 0-RTT early data, sets ALPN `h3`,
//! supports optional mTLS client certificate verification, and redacts private
//! key material in `Debug` output.

use std::fmt;
use std::sync::Arc;

use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::server::WebPkiClientVerifier;
use rustls::RootCertStore;

use crate::error::H3Error;

/// ALPN protocol identifier for HTTP/3.
pub const ALPN_H3: &[u8] = b"h3";

/// Verified peer certificate chain extracted from an mTLS QUIC connection.
#[derive(Clone)]
pub struct PeerIdentity {
    certs: Vec<CertificateDer<'static>>,
}

impl PeerIdentity {
    /// Creates a new peer identity from a DER-encoded certificate chain.
    pub fn new(certs: Vec<CertificateDer<'static>>) -> Self {
        Self { certs }
    }

    /// Returns the peer's DER-encoded certificate chain (leaf first).
    pub fn certs(&self) -> &[CertificateDer<'static>] {
        &self.certs
    }

    /// Returns `true` if the peer presented at least one certificate.
    pub fn has_certs(&self) -> bool {
        !self.certs.is_empty()
    }
}

impl fmt::Debug for PeerIdentity {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PeerIdentity")
            .field("cert_count", &self.certs.len())
            .finish()
    }
}

/// Server-side TLS 1.3 configuration for [`crate::H3Server`].
///
/// Always enforces TLS 1.3 only, disables 0-RTT early data, and negotiates
/// ALPN `h3`. Private keys and raw certificate bytes are redacted in `Debug`.
pub struct TlsConfig {
    cert_chain: Vec<CertificateDer<'static>>,
    private_key: PrivateKeyDer<'static>,
    client_ca_certs: Option<Vec<CertificateDer<'static>>>,
}

impl TlsConfig {
    /// Creates a new server TLS configuration from a certificate chain and key.
    pub fn new(
        cert_chain: Vec<CertificateDer<'static>>,
        private_key: PrivateKeyDer<'static>,
    ) -> Self {
        Self {
            cert_chain,
            private_key,
            client_ca_certs: None,
        }
    }

    /// Enables mutual TLS (mTLS) by requiring client certificates signed by
    /// one of the supplied CA certificates.
    pub fn with_client_ca(mut self, ca_certs: Vec<CertificateDer<'static>>) -> Self {
        self.client_ca_certs = Some(ca_certs);
        self
    }

    /// Returns `true` when mTLS client certificate verification is enabled.
    pub fn mtls_enabled(&self) -> bool {
        self.client_ca_certs.is_some()
    }

    /// Builds a validated `rustls::ServerConfig` enforcing TLS 1.3 with
    /// `aws-lc-rs` (hybrid `X25519MLKEM768` preferred key exchange), ALPN `h3`,
    /// and disabled 0-RTT.
    pub fn build_server_config(&self) -> Result<rustls::ServerConfig, H3Error> {
        if self.cert_chain.is_empty() {
            return Err(H3Error::InvalidConfig(
                "server certificate chain must not be empty".to_string(),
            ));
        }

        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let builder = rustls::ServerConfig::builder_with_provider(Arc::clone(&provider))
            .with_protocol_versions(&[&rustls::version::TLS13])
            .map_err(|e| H3Error::Tls(e.to_string()))?;

        let mut server_config = match &self.client_ca_certs {
            Some(ca_certs) => {
                if ca_certs.is_empty() {
                    return Err(H3Error::InvalidConfig(
                        "mTLS client CA list must not be empty".to_string(),
                    ));
                }
                let mut roots = RootCertStore::empty();
                for cert in ca_certs {
                    roots
                        .add(cert.clone())
                        .map_err(|e| H3Error::Tls(e.to_string()))?;
                }
                let verifier = WebPkiClientVerifier::builder_with_provider(
                    Arc::new(roots),
                    Arc::clone(&provider),
                )
                .build()
                .map_err(|e| H3Error::Tls(e.to_string()))?;

                builder
                    .with_client_cert_verifier(verifier)
                    .with_single_cert(self.cert_chain.clone(), self.private_key.clone_key())
                    .map_err(|e| H3Error::Tls(e.to_string()))?
            }
            None => builder
                .with_no_client_auth()
                .with_single_cert(self.cert_chain.clone(), self.private_key.clone_key())
                .map_err(|e| H3Error::Tls(e.to_string()))?,
        };

        server_config.alpn_protocols = vec![ALPN_H3.to_vec()];
        server_config.max_early_data_size = 0;

        Ok(server_config)
    }
}

impl fmt::Debug for TlsConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TlsConfig")
            .field("cert_chain_len", &self.cert_chain.len())
            .field("private_key", &"[REDACTED]")
            .field("mtls_enabled", &self.mtls_enabled())
            .field("alpn", &"h3")
            .field("tls_version", &"1.3")
            .field("zero_rtt", &false)
            .finish()
    }
}

/// Client-side TLS 1.3 configuration for [`crate::H3Client`].
///
/// Always enforces TLS 1.3 only, disables 0-RTT early data, and negotiates
/// ALPN `h3`. Client private keys are redacted in `Debug`.
pub struct ClientTlsConfig {
    root_certs: Vec<CertificateDer<'static>>,
    client_identity: Option<(Vec<CertificateDer<'static>>, PrivateKeyDer<'static>)>,
}

impl ClientTlsConfig {
    /// Creates a client TLS configuration trusting the supplied root CA certs.
    pub fn new(root_certs: Vec<CertificateDer<'static>>) -> Self {
        Self {
            root_certs,
            client_identity: None,
        }
    }

    /// Configures a client certificate chain and private key for mTLS.
    pub fn with_client_identity(
        mut self,
        cert_chain: Vec<CertificateDer<'static>>,
        private_key: PrivateKeyDer<'static>,
    ) -> Self {
        self.client_identity = Some((cert_chain, private_key));
        self
    }

    /// Returns `true` when a client mTLS identity is configured.
    pub fn has_client_identity(&self) -> bool {
        self.client_identity.is_some()
    }

    /// Builds a validated `rustls::ClientConfig` enforcing TLS 1.3 with
    /// `aws-lc-rs` (hybrid `X25519MLKEM768` preferred key exchange), ALPN `h3`,
    /// and disabled 0-RTT.
    pub fn build_client_config(&self) -> Result<rustls::ClientConfig, H3Error> {
        if self.root_certs.is_empty() {
            return Err(H3Error::InvalidConfig(
                "client root certificate store must not be empty".to_string(),
            ));
        }

        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let mut roots = RootCertStore::empty();
        for cert in &self.root_certs {
            roots
                .add(cert.clone())
                .map_err(|e| H3Error::Tls(e.to_string()))?;
        }

        let builder = rustls::ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13])
            .map_err(|e| H3Error::Tls(e.to_string()))?
            .with_root_certificates(roots);

        let mut client_config = match &self.client_identity {
            Some((certs, key)) => {
                if certs.is_empty() {
                    return Err(H3Error::InvalidConfig(
                        "client certificate chain must not be empty".to_string(),
                    ));
                }
                builder
                    .with_client_auth_cert(certs.clone(), key.clone_key())
                    .map_err(|e| H3Error::Tls(e.to_string()))?
            }
            None => builder.with_no_client_auth(),
        };

        client_config.alpn_protocols = vec![ALPN_H3.to_vec()];
        client_config.enable_early_data = false;

        Ok(client_config)
    }
}

impl fmt::Debug for ClientTlsConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ClientTlsConfig")
            .field("root_cert_count", &self.root_certs.len())
            .field("has_client_identity", &self.has_client_identity())
            .field("client_private_key", &"[REDACTED]")
            .field("alpn", &"h3")
            .field("tls_version", &"1.3")
            .field("zero_rtt", &false)
            .finish()
    }
}
