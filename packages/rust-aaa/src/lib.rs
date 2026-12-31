//! JWT signing and verification primitives shared across PenguinTech's
//! Rust services (`node-agent`, `testserver-rs`, `hub-router-rs`),
//! replacing three independent reimplementations of the same
//! alg-confusion-safe verify + short-lived-JWT sign logic.
//!
//! ## Algorithm policy
//!
//! - **Elliptic-curve family — primary/preferred (sign + verify)**:
//!   `ES384` (NIST P-384, SHA-384) and `ES512` (NIST P-521, SHA-512).
//!   [`JwtSigner`] signs with whichever of these two curves the supplied
//!   PKCS#8 private key uses, and [`JwtVerifier`] verifies them.
//! - **`RS256` (RSA, 4096-bit minimum) — legacy backup, verify-only**:
//!   Existing Python issuers that cannot yet sign P-384/P-521 keep
//!   working; this crate never mints an `RS256` token and rejects RSA
//!   keys below 4096 bits at construction time.
//! - **Blocked / forbidden, unconditionally**: `ES256` (P-256) and
//!   `EdDSA` (Ed25519) are hard-blocked on both signing and verification
//!   (ECC curves at or below 256 bits are treated as compromised). Every
//!   HMAC variant (`HS256`/`HS384`/`HS512`) and `alg: none` are also
//!   rejected unconditionally.
//!
//! ## ML-DSA Roadmap
//!
//! Post-quantum JWT signing and verification will adopt FIPS 204:
//!
//! - **`ML-DSA-65`** (default, NIST Security Level 3, OID
//!   `2.16.840.1.101.3.4.3.18`)
//! - **`ML-DSA-87`** (NIST Security Level 5, OID
//!   `2.16.840.1.101.3.4.3.19`)
//!
//! These algorithms will be enabled once IETF JOSE PQC `alg` framing is
//! finalized and the Rust `ml-dsa` crate reaches `1.0`. Because
//! [`JwtSigner`] and [`JwtVerifier`] already derive the algorithm from
//! the parsed key material and expose opaque handles, adding `ML-DSA-65`
//! and `ML-DSA-87` will require zero breaking changes to callers.
//! Until then, `P-256` (`ES256`) and `Ed25519` (`EdDSA`) remain
//! hard-blocked, `ES384`/`ES512` are the required primary algorithms, and
//! `RSA-4096` (`RS256`) remains the verify-only fallback.
//!
//! [`JwtSigner`] signs [`Claims`] into a compact `ES384` or `ES512` JWS.
//! [`JwtVerifier`] is built from exactly one public key via
//! [`JwtVerifier::builder`]; the algorithm it accepts is *derived from
//! that key's own type* (EC curve or RSA), never supplied by the caller.
//! The builder requires an `aud` and `iss` pin — construction fails
//! without them, so a verifier cannot accept tokens minted for other
//! services. Verification also enforces `exp` (max 24h lifetime), `nbf`,
//! and at most 60 seconds of clock-skew leeway.
//!
//! **No bundled multi-algorithm JWT crate or `ring`**: general-purpose
//! Rust JWT libraries (`jsonwebtoken`, `jwt-simple`) pull in the `rsa`
//! crate (RUSTSEC-2023-0071, Marvin Attack timing sidechannel) alongside
//! EC support. This crate implements JWS framing directly over
//! `aws-lc-rs` (`ES384`/`RS256` verification), `p384` (`ES384` signing),
//! and `p521` (`ES512` signing and verification). Neither `ring` nor
//! `rsa` appears in `cargo tree`, and `cargo deny check` carries no
//! advisory ignores.
//!
//! ```
//! use penguin_aaa::{Claims, JwtSigner, JwtVerifier, SigningAlgorithm};
//!
//! # fn generate_test_keypair() -> (String, String) {
//! #     use p384::ecdsa::{SigningKey, VerifyingKey};
//! #     use p384::pkcs8::{EncodePrivateKey, EncodePublicKey, LineEnding};
//! #     let mut bytes = [0u8; 48];
//! #     getrandom::fill(&mut bytes).unwrap();
//! #     let signing_key = SigningKey::from_slice(&bytes).unwrap();
//! #     let private_pem = signing_key.to_pkcs8_pem(LineEnding::LF).unwrap().to_string();
//! #     let public_pem = VerifyingKey::from(&signing_key).to_public_key_pem(LineEnding::LF).unwrap();
//! #     (private_pem, public_pem)
//! # }
//! let (private_pem, public_pem) = generate_test_keypair();
//! let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())?;
//! assert_eq!(signer.algorithm(), SigningAlgorithm::Es384);
//! let verifier = JwtVerifier::builder(public_pem.as_bytes())
//!     .audience("hub-api")
//!     .issuer("auth.penguintech.io")
//!     .build()?;
//! assert_eq!(verifier.algorithm(), "ES384");
//!
//! let iat = std::time::SystemTime::now()
//!     .duration_since(std::time::UNIX_EPOCH)
//!     .map_err(|e| penguin_aaa::AaaError::Signing(e.to_string()))?
//!     .as_secs() as i64;
//! let claims = Claims::new("user-123", "auth.penguintech.io", "hub-api", iat, iat + 3600, "users:read");
//! let token = signer.sign(&claims)?;
//! let verified = verifier.verify(&token)?;
//! assert_eq!(verified.sub, "user-123");
//! # Ok::<(), penguin_aaa::AaaError>(())
//! ```

mod claims;
mod error;
mod key;
mod signer;
mod token;
mod verifier;

pub use claims::Claims;
pub use error::AaaError;
#[allow(deprecated)]
pub use signer::Es256Signer;
pub use signer::{JwtSigner, SigningAlgorithm};
#[allow(deprecated)]
pub use verifier::{Es256Verifier, Es256VerifierBuilder};
pub use verifier::{JwtVerifier, JwtVerifierBuilder};
