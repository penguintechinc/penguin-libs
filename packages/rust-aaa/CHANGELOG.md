# Changelog

## 0.3.0

PQC & ECC hardening release; contains breaking changes (pre-1.0 minor bump).

### Breaking
- Renamed `Es256Signer` → `JwtSigner`, `Es256Verifier` → `JwtVerifier`, and `Es256VerifierBuilder` → `JwtVerifierBuilder` (deprecated compatibility aliases remain exported).
- Replaced `p256` and `ring` dependencies with `p384` and `aws-lc-rs` (default features only; no `bindgen`, `fips`, or `ssl`).
- Hard-blocked `P-256` (`ES256`) and `Ed25519` (`EdDSA`) on both private-key signing and public-key verification; both now return `AaaError::InvalidKey`.
- Updated `AaaError::InvalidKey` display string from `"invalid ES256 key material: {0}"` to `"invalid key material: {0}"`.

### Added
- `SigningAlgorithm` (`Es384` / `Es512`) with `as_str()`.
- `JwtSigner::from_es384_pem`, `JwtSigner::from_es512_pem`, and `JwtSigner::algorithm()` supporting both `ES384` (P-384, 96-byte `r || s`) and `ES512` (P-521, 132-byte `r || s`) signing.
- `JwtVerifier::algorithm(&self) -> &'static str`.
- PKCS#8 `OneAsymmetricKey`/`PrivateKeyInfo` curve detection (`detect_private_ec_key`) rejecting blocked curves and unsupported algorithms before constructing a signing key.
- Documented FIPS 204 ML-DSA roadmap (`ML-DSA-65` default, OID `2.16.840.1.101.3.4.3.18`; `ML-DSA-87`, OID `2.16.840.1.101.3.4.3.19`) in crate docs and `README.md`.

### Security
- Zero `ring` and zero `rsa` entries in the dependency graph.
- ECC curves at or below 256 bits (`P-256`/`ES256`, `Ed25519`/`EdDSA`) rejected unconditionally.
- `RS256` remains verify-only with a 4096-bit minimum modulus enforced at build time (2048-bit and 3072-bit rejected).

## 0.2.0

Security hardening release; contains breaking changes (pre-1.0 minor bump; `rust-aaa-v0.1.0` is tagged).

### Breaking
- `Es256Verifier::builder(..).audience(..).issuer(..).build()` replaces direct construction. Audience and issuer are mandatory; `build()` returns `AaaError::Config` if either is unset or empty.
- Algorithm is derived from the key type; tokens whose `alg` does not match are rejected. HMAC and `none` are never accepted.

### Security
- `iat` is now bounded against the current time: tokens with `iat` more than 60s in the future are rejected (previously `iat = now + 10y, exp = iat + 1h` verified).
- `exp` required, `nbf` enforced, token lifetime (`exp - iat`) capped at 24h, clock-skew leeway capped at 60s.
- Header `alg` from untrusted tokens is never echoed into error text.
- Dependency updates: `p256`/`p521` 0.14.
