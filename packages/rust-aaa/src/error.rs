//! Error type for JWT sign/verify operations.

/// Errors from JWT key loading, signing, or verification.
///
/// Verification failures deliberately collapse every underlying failure
/// mode (malformed token structure, bad base64, disallowed `alg`, bad
/// signature, expired, missing required claim, audience/issuer mismatch)
/// into one [`AaaError::Verification`] variant carrying a description —
/// callers must never branch behavior on *why* a token failed to verify,
/// only on the fact that it did (see security.md: a credential failure
/// must never leak which check failed to the caller).
#[derive(Debug, thiserror::Error)]
pub enum AaaError {
    /// The supplied PEM was not valid, supported key material (for
    /// example, malformed PEM/DER, a blocked P-256/Ed25519 key, or an
    /// RSA key below the 4096-bit minimum).
    #[error("invalid key material: {0}")]
    InvalidKey(String),

    /// Signing a claim set failed (only reachable with a malformed key
    /// that slipped past construction, or an unserializable claim set).
    #[error("token signing failed: {0}")]
    Signing(String),

    /// Token structure, signature, expiration, or required-claim
    /// verification failed.
    #[error("token verification failed: {0}")]
    Verification(String),

    /// Verifier construction was missing a mandatory setting (audience or
    /// issuer pin). Raised at build time, never at verify time.
    #[error("invalid verifier configuration: {0}")]
    Config(String),
}
