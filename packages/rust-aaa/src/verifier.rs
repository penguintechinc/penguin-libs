//! JWT verification: `ES384` (P-384) and `ES512` (P-521) — primary and
//! preferred — plus `RS256` (RSA, 4096-bit minimum), accepted only as a
//! legacy backup. `ES256` (P-256), `EdDSA` (Ed25519), every HMAC variant
//! (`HS256`/`HS384`/`HS512`), and `alg: none` are rejected unconditionally.
//! See the crate root doc for the full algorithm policy, why no bundled
//! multi-algorithm JWT crate is used, and the ML-DSA roadmap.

use p521::ecdsa::signature::Verifier as _;

use crate::claims::Claims;
use crate::error::AaaError;
use crate::key::{DetectedKey, detect};
use crate::token::{Header, MAX_TOKEN_BYTES, b64url_decode};

/// Verifies a JWT signed with one of three accepted algorithms (`ES384`,
/// `ES512`, or legacy 4096-bit `RS256`) and returns the decoded
/// [`Claims`]. `ES256` (P-256), `EdDSA` (Ed25519), every HMAC variant
/// (`HS256`/`HS384`/`HS512`), and `alg: none` are rejected.
///
/// A verifier is built from exactly one public key, and the accepted
/// algorithm is *derived from that key's own type* (EC curve or RSA),
/// never supplied separately by the caller. This closes the alg-confusion
/// surface structurally: there is no configuration path where a verifier
/// holding an EC key would ever attempt RSA verification (or vice versa)
/// for a relabeled token, and a token's declared `alg` must match what the
/// key cryptographically is before signature verification is even
/// attempted.
pub struct JwtVerifier {
    key: VerifyKey,
    expected_audience: String,
    expected_issuer: String,
    require_tenant: bool,
    expected_typ: Option<String>,
}

/// Maximum accepted token lifetime (`exp - iat`), the platform's 24-hour
/// ceiling for any token. Not configurable: raising it is a policy change.
const MAX_TOKEN_LIFETIME_SECS: i64 = 86_400;

/// Clock-skew leeway applied to the `exp` and `nbf` checks. Capped small
/// so a stale token cannot be replayed long after it should have died.
const CLOCK_SKEW_LEEWAY_SECS: i64 = 60;

/// Builder for [`JwtVerifier`]. `audience` and `issuer` are mandatory:
/// [`JwtVerifierBuilder::build`] fails if either is unset, so a verifier
/// that would accept tokens minted for any service cannot be constructed.
pub struct JwtVerifierBuilder {
    public_key_pem: Vec<u8>,
    audience: Option<String>,
    issuer: Option<String>,
    require_tenant: bool,
    expected_typ: Option<String>,
}

// Manual `Debug`: never print key material.
impl std::fmt::Debug for JwtVerifierBuilder {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JwtVerifierBuilder")
            .field("audience", &self.audience)
            .field("issuer", &self.issuer)
            .field("require_tenant", &self.require_tenant)
            .finish_non_exhaustive()
    }
}

/// The verification backend for one detected key type. `aws-lc-rs` covers
/// `ES384` (P-384) and `RS256` (RSA, PKCS#1-v1.5-SHA256) with no `rsa`
/// crate or `ring` dependency; `p521` covers `ES512` (P-521).
enum VerifyKey {
    /// ES384: raw uncompressed SEC1 P-384 point.
    Es384(Vec<u8>),
    /// ES512: parsed P-521 verifying key.
    Es512(p521::ecdsa::VerifyingKey),
    /// RS256 (legacy backup): raw PKCS#1 `RSAPublicKey` DER, already
    /// confirmed >= the crate's RSA minimum modulus size (4096 bits).
    Rs256(Vec<u8>),
}

// `JwtVerifier`'s own `Debug` below never delegates to `key` (there's no
// value in exposing key bytes even through a derived `Debug`), so
// `VerifyKey` itself doesn't need one.
impl std::fmt::Debug for JwtVerifier {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JwtVerifier")
            .field("algorithm", &self.algorithm())
            .finish_non_exhaustive()
    }
}

impl JwtVerifierBuilder {
    /// Requires the token's `aud` claim to equal `audience` (mandatory).
    #[must_use]
    pub fn audience(mut self, audience: &str) -> Self {
        self.audience = Some(audience.to_string());
        self
    }

    /// Requires the token's `iss` claim to equal `issuer` (mandatory).
    #[must_use]
    pub fn issuer(mut self, issuer: &str) -> Self {
        self.issuer = Some(issuer.to_string());
        self
    }

    /// Requires a non-empty `tenant` claim; tokens without one are rejected.
    #[must_use]
    pub fn require_tenant(mut self) -> Self {
        self.require_tenant = true;
        self
    }

    /// Requires the header `typ` (if present) to equal this value
    /// (case-insensitive) instead of the default `JWT` / `at+jwt`.
    #[must_use]
    pub fn typ(mut self, typ: &str) -> Self {
        self.expected_typ = Some(typ.to_string());
        self
    }

    /// Parses the key and produces the verifier. Fails with
    /// [`AaaError::Config`] when `audience` or `issuer` is unset or empty,
    /// and with [`AaaError::InvalidKey`] for unusable or blocked key
    /// material (including P-256, Ed25519, and RSA under 4096 bits).
    pub fn build(self) -> Result<JwtVerifier, AaaError> {
        let audience = self.audience.filter(|a| !a.is_empty()).ok_or_else(|| {
            AaaError::Config("audience is required and must be non-empty".to_string())
        })?;
        let issuer = self.issuer.filter(|i| !i.is_empty()).ok_or_else(|| {
            AaaError::Config("issuer is required and must be non-empty".to_string())
        })?;
        let pem_str = std::str::from_utf8(&self.public_key_pem)
            .map_err(|e| AaaError::InvalidKey(e.to_string()))?;
        let key = match detect(pem_str)? {
            DetectedKey::Es384(raw) => VerifyKey::Es384(raw),
            DetectedKey::Es512(raw) => {
                let verifying_key = p521::ecdsa::VerifyingKey::from_sec1_bytes(&raw)
                    .map_err(|e| AaaError::InvalidKey(e.to_string()))?;
                VerifyKey::Es512(verifying_key)
            }
            DetectedKey::Rs256(raw) => VerifyKey::Rs256(raw),
        };
        Ok(JwtVerifier {
            key,
            expected_audience: audience,
            expected_issuer: issuer,
            require_tenant: self.require_tenant,
            expected_typ: self.expected_typ,
        })
    }
}

impl JwtVerifier {
    /// Starts a builder from an SPKI-wrapped public key PEM
    /// (`-----BEGIN PUBLIC KEY-----`). Call [`JwtVerifierBuilder::audience`]
    /// and [`JwtVerifierBuilder::issuer`], then [`JwtVerifierBuilder::build`].
    #[must_use]
    pub fn builder(public_key_pem: &[u8]) -> JwtVerifierBuilder {
        JwtVerifierBuilder {
            public_key_pem: public_key_pem.to_vec(),
            audience: None,
            issuer: None,
            require_tenant: false,
            expected_typ: None,
        }
    }

    /// Returns the single JWS `alg` identifier (`"ES384"`, `"ES512"`, or
    /// `"RS256"`) derived from this verifier's public key.
    #[must_use]
    pub fn algorithm(&self) -> &'static str {
        match &self.key {
            VerifyKey::Es384(_) => "ES384",
            VerifyKey::Es512(_) => "ES512",
            VerifyKey::Rs256(_) => "RS256",
        }
    }

    /// Verifies the signature segment against `signing_input` using the
    /// backend matching this verifier's key. Every failure mode — bad
    /// signature length, cryptographic mismatch — collapses to a single
    /// opaque error string; see [`AaaError::Verification`].
    fn verify_signature(&self, signing_input: &str, sig_bytes: &[u8]) -> Result<(), String> {
        match &self.key {
            VerifyKey::Es384(raw) => aws_lc_rs::signature::UnparsedPublicKey::new(
                &aws_lc_rs::signature::ECDSA_P384_SHA384_FIXED,
                raw,
            )
            .verify(signing_input.as_bytes(), sig_bytes)
            .map_err(|e| e.to_string()),
            VerifyKey::Rs256(raw) => aws_lc_rs::signature::UnparsedPublicKey::new(
                &aws_lc_rs::signature::RSA_PKCS1_2048_8192_SHA256,
                raw,
            )
            .verify(signing_input.as_bytes(), sig_bytes)
            .map_err(|e| e.to_string()),
            VerifyKey::Es512(verifying_key) => {
                let signature =
                    p521::ecdsa::Signature::from_slice(sig_bytes).map_err(|e| e.to_string())?;
                verifying_key
                    .verify(signing_input.as_bytes(), &signature)
                    .map_err(|e| e.to_string())
            }
        }
    }

    /// Verifies structure, `alg`, signature, expiration, and
    /// audience/issuer, returning the decoded [`Claims`] on success. Every
    /// failure mode collapses to [`AaaError::Verification`] — see that
    /// variant's docs.
    pub fn verify(&self, token: &str) -> Result<Claims, AaaError> {
        if token.len() > MAX_TOKEN_BYTES {
            return Err(AaaError::Verification("token too large".to_string()));
        }
        let mut segments = token.split('.');
        let (Some(header_b64), Some(payload_b64), Some(sig_b64), None) = (
            segments.next(),
            segments.next(),
            segments.next(),
            segments.next(),
        ) else {
            return Err(AaaError::Verification(
                "malformed token: expected exactly 3 '.'-separated segments".to_string(),
            ));
        };

        let header_bytes =
            b64url_decode(header_b64).map_err(|e| AaaError::Verification(e.to_string()))?;
        let header_value: serde_json::Value = serde_json::from_slice(&header_bytes)
            .map_err(|e| AaaError::Verification(e.to_string()))?;
        if header_value.get("crit").is_some() {
            return Err(AaaError::Verification(
                "unsupported critical header".to_string(),
            ));
        }
        let header: Header = serde_json::from_value(header_value)
            .map_err(|e| AaaError::Verification(e.to_string()))?;
        if let Some(typ) = &header.typ {
            let ok = match &self.expected_typ {
                Some(want) => typ.eq_ignore_ascii_case(want),
                None => typ.eq_ignore_ascii_case("JWT") || typ.eq_ignore_ascii_case("at+jwt"),
            };
            if !ok {
                return Err(AaaError::Verification("unexpected token type".to_string()));
            }
        }
        let expected_alg = self.algorithm();
        if header.alg != expected_alg {
            // Fixed text: the header `alg` is untrusted and must never be echoed.
            return Err(AaaError::Verification(format!(
                "algorithm does not match this verifier's key (expects {expected_alg})"
            )));
        }

        let sig_bytes =
            b64url_decode(sig_b64).map_err(|e| AaaError::Verification(e.to_string()))?;
        let signing_input = format!("{header_b64}.{payload_b64}");
        self.verify_signature(&signing_input, &sig_bytes)
            .map_err(AaaError::Verification)?;

        let payload_bytes =
            b64url_decode(payload_b64).map_err(|e| AaaError::Verification(e.to_string()))?;
        let claims: Claims = serde_json::from_slice(&payload_bytes)
            .map_err(|e| AaaError::Verification(e.to_string()))?;

        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(|e| AaaError::Verification(e.to_string()))?
            .as_secs() as i64;
        // Untrusted i64 arithmetic: checked/saturating so hostile values
        // fail closed instead of wrapping or panicking.
        let lifetime = claims
            .exp
            .checked_sub(claims.iat)
            .ok_or_else(|| AaaError::Verification("token lifetime is out of range".to_string()))?;
        if lifetime < 0 {
            return Err(AaaError::Verification("exp precedes iat".to_string()));
        }
        if lifetime > MAX_TOKEN_LIFETIME_SECS {
            return Err(AaaError::Verification(
                "token lifetime exceeds the 24h maximum".to_string(),
            ));
        }
        if claims.iat > now.saturating_add(CLOCK_SKEW_LEEWAY_SECS) {
            return Err(AaaError::Verification(
                "token issued in the future".to_string(),
            ));
        }
        if now.saturating_sub(CLOCK_SKEW_LEEWAY_SECS) > claims.exp {
            return Err(AaaError::Verification("token expired".to_string()));
        }
        if let Some(nbf) = claims.nbf
            && now.saturating_add(CLOCK_SKEW_LEEWAY_SECS) < nbf
        {
            return Err(AaaError::Verification("token not yet valid".to_string()));
        }
        if claims.aud != self.expected_audience {
            return Err(AaaError::Verification(format!(
                "audience mismatch: expected {:?}",
                self.expected_audience
            )));
        }
        if claims.iss != self.expected_issuer {
            return Err(AaaError::Verification(format!(
                "issuer mismatch: expected {:?}",
                self.expected_issuer
            )));
        }

        if self.require_tenant && claims.tenant.as_deref().is_none_or(str::is_empty) {
            return Err(AaaError::Verification("tenant claim required".to_string()));
        }

        Ok(claims)
    }
}

/// Deprecated compatibility alias for [`JwtVerifier`].
#[deprecated(
    note = "renamed to JwtVerifier; P-256/ES256 and Ed25519/EdDSA are blocked — use P-384 (ES384), P-521 (ES512), or RSA-4096 (RS256)"
)]
pub type Es256Verifier = JwtVerifier;

/// Deprecated compatibility alias for [`JwtVerifierBuilder`].
#[deprecated(
    note = "renamed to JwtVerifierBuilder; P-256/ES256 and Ed25519/EdDSA are blocked — use P-384 (ES384), P-521 (ES512), or RSA-4096 (RS256)"
)]
pub type Es256VerifierBuilder = JwtVerifierBuilder;
