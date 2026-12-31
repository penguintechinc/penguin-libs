//! Minimal JWS (compact serialization) framing shared by [`crate::JwtSigner`]
//! and [`crate::JwtVerifier`] — base64url (no padding) encode/decode plus
//! the one fixed header shape this crate ever produces or accepts.

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use serde::{Deserialize, Serialize};

/// The only JWS header shape this crate ever produces or accepts. `alg`
/// is a plain `String` field here (not an enum) because it must always be
/// *read* off an untrusted token and compared against the verifier key's
/// expected algorithm — see [`crate::JwtVerifier::verify`], which rejects
/// anything else before ever looking at the signature.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub(crate) struct Header {
    pub(crate) alg: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) typ: Option<String>,
}

/// Maximum accepted raw token size in bytes, checked before any base64
/// decoding so hostile oversized input is never allocated/decoded.
pub(crate) const MAX_TOKEN_BYTES: usize = 16 * 1024;

impl Header {
    /// Builds a `JWT` header declaring the given JWS `alg`.
    pub(crate) fn for_alg(alg: &str) -> Self {
        Self {
            alg: alg.to_string(),
            typ: Some("JWT".to_string()),
        }
    }
}

/// Base64url-encodes (no padding) — the JWS-mandated encoding for each of
/// a compact token's three segments.
pub(crate) fn b64url_encode(input: &[u8]) -> String {
    URL_SAFE_NO_PAD.encode(input)
}

/// Base64url-decodes (no padding).
pub(crate) fn b64url_decode(input: &str) -> Result<Vec<u8>, base64::DecodeError> {
    URL_SAFE_NO_PAD.decode(input)
}
