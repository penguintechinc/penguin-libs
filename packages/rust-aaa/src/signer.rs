//! ES384/ES512 JWT signing — hand-rolled JWS framing over `p384`/`p521`
//! (NIST P-384 with SHA-384 and NIST P-521 with SHA-512, RFC 6979
//! deterministic nonces). See the crate root doc for why this doesn't go
//! through a bundled multi-algorithm JWT crate and for the ML-DSA roadmap.

use p384::ecdsa::signature::Signer as _;

use crate::claims::Claims;
use crate::error::AaaError;
use crate::key::{DetectedPrivateKey, detect_private_ec_key};
use crate::token::{Header, b64url_encode};

/// Signing algorithms supported by [`JwtSigner`].
///
/// `P-256` (`ES256`) and `Ed25519` (`EdDSA`) are explicitly blocked.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SigningAlgorithm {
    /// ECDSA over NIST P-384 with SHA-384 (`ES384`, 96-byte `r || s`).
    Es384,
    /// ECDSA over NIST P-521 with SHA-512 (`ES512`, 132-byte `r || s`).
    Es512,
}

impl SigningAlgorithm {
    /// Returns the JWS `alg` header string for this algorithm.
    #[must_use]
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Es384 => "ES384",
            Self::Es512 => "ES512",
        }
    }
}

#[derive(Clone)]
enum SignKey {
    Es384(p384::ecdsa::SigningKey),
    Es512(p521::ecdsa::SigningKey),
}

/// Signs [`Claims`] into a compact `ES384` (ECDSA P-384, SHA-384) or
/// `ES512` (ECDSA P-521, SHA-512) JWS.
///
/// Key-file loading, PEM permission checks (K8s Secret mount mode
/// enforcement), and service-specific claim wrappers stay in callers —
/// this crate owns only the "given a private key and a claim set, produce
/// a token" primitive.
#[derive(Clone)]
pub struct JwtSigner {
    key: SignKey,
}

impl std::fmt::Debug for JwtSigner {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JwtSigner")
            .field("algorithm", &self.algorithm().as_str())
            .finish_non_exhaustive()
    }
}

impl JwtSigner {
    /// Builds a signer from an EC P-384 or P-521 private key in PKCS#8 PEM
    /// (`-----BEGIN PRIVATE KEY-----`) format.
    ///
    /// Explicitly rejects `P-256` (`ES256`), `Ed25519` (`EdDSA`), and any
    /// other unsupported key type with [`AaaError::InvalidKey`].
    pub fn from_ec_pem(private_key_pem: &[u8]) -> Result<Self, AaaError> {
        let pem = std::str::from_utf8(private_key_pem)
            .map_err(|e| AaaError::InvalidKey(e.to_string()))?;
        let key = match detect_private_ec_key(pem)? {
            DetectedPrivateKey::Es384(sk) => SignKey::Es384(sk),
            DetectedPrivateKey::Es512(sk) => SignKey::Es512(sk),
        };
        Ok(Self { key })
    }

    /// Builds a signer strictly from an EC P-384 (`ES384`) PKCS#8 PEM
    /// private key. Returns [`AaaError::InvalidKey`] for any other key
    /// type (including P-521, P-256, and Ed25519).
    pub fn from_es384_pem(private_key_pem: &[u8]) -> Result<Self, AaaError> {
        let signer = Self::from_ec_pem(private_key_pem)?;
        match signer.key {
            SignKey::Es384(_) => Ok(signer),
            SignKey::Es512(_) => Err(AaaError::InvalidKey(
                "expected a P-384 (ES384) private key, got P-521 (ES512)".to_string(),
            )),
        }
    }

    /// Builds a signer strictly from an EC P-521 (`ES512`) PKCS#8 PEM
    /// private key. Returns [`AaaError::InvalidKey`] for any other key
    /// type (including P-384, P-256, and Ed25519).
    pub fn from_es512_pem(private_key_pem: &[u8]) -> Result<Self, AaaError> {
        let signer = Self::from_ec_pem(private_key_pem)?;
        match signer.key {
            SignKey::Es512(_) => Ok(signer),
            SignKey::Es384(_) => Err(AaaError::InvalidKey(
                "expected a P-521 (ES512) private key, got P-384 (ES384)".to_string(),
            )),
        }
    }

    /// Returns the signing algorithm derived from this signer's key.
    #[must_use]
    pub fn algorithm(&self) -> SigningAlgorithm {
        match &self.key {
            SignKey::Es384(_) => SigningAlgorithm::Es384,
            SignKey::Es512(_) => SigningAlgorithm::Es512,
        }
    }

    /// Signs `claims` into a compact JWS: base64url(header) + "." +
    /// base64url(claims), ECDSA-signed over that exact byte string with
    /// SHA-384 (`ES384`, 96-byte fixed `r || s`) or SHA-512 (`ES512`,
    /// 132-byte fixed `r || s`), appended as a third base64url segment.
    pub fn sign(&self, claims: &Claims) -> Result<String, AaaError> {
        let alg = self.algorithm();
        let header_json = serde_json::to_vec(&Header::for_alg(alg.as_str()))
            .map_err(|e| AaaError::Signing(e.to_string()))?;
        let payload_json =
            serde_json::to_vec(claims).map_err(|e| AaaError::Signing(e.to_string()))?;
        let signing_input = format!(
            "{}.{}",
            b64url_encode(&header_json),
            b64url_encode(&payload_json)
        );

        let sig_b64 = match &self.key {
            SignKey::Es384(sk) => {
                let signature: p384::ecdsa::Signature = sk
                    .try_sign(signing_input.as_bytes())
                    .map_err(|e| AaaError::Signing(e.to_string()))?;
                b64url_encode(&signature.to_bytes())
            }
            SignKey::Es512(sk) => {
                let signature: p521::ecdsa::Signature = sk
                    .try_sign(signing_input.as_bytes())
                    .map_err(|e| AaaError::Signing(e.to_string()))?;
                b64url_encode(&signature.to_bytes())
            }
        };

        Ok(format!("{signing_input}.{sig_b64}"))
    }
}

/// Deprecated compatibility alias for [`JwtSigner`].
#[deprecated(
    note = "renamed to JwtSigner; P-256/ES256 signing is blocked — use P-384 (ES384) or P-521 (ES512)"
)]
pub type Es256Signer = JwtSigner;
