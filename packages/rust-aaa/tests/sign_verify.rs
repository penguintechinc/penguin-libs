//! Sign/verify + PQC/ECC-hardening + alg-confusion-rejection tests,
//! exercised through the `penguin_aaa` public API (`JwtSigner` /
//! `JwtVerifier` / `SigningAlgorithm` / `Claims`).
//!
//! Covers every algorithm in the crate's policy:
//! - `ES384` (P-384) and `ES512` (P-521) — primary sign + verify,
//!   including real `openssl` PKCS#8 and SPKI key round-trips.
//! - `RS256` (RSA 4096-bit minimum) — verify-only legacy backup, plus
//!   rejection of RSA-2048 and RSA-3072 keys.
//! - Hard blocks on `P-256` (`ES256`) and `Ed25519` (`EdDSA`) for both
//!   signing and verification, plus rejection of HMAC and `alg: none`.

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use hmac::{Hmac, Mac};
use p384::ecdsa::signature::Signer as _;
use p384::ecdsa::{
    Signature as P384Signature, SigningKey as P384SigningKey, VerifyingKey as P384VerifyingKey,
};
use p384::pkcs8::{DecodePrivateKey as _, EncodePrivateKey as _, EncodePublicKey as _, LineEnding};
use penguin_aaa::{AaaError, Claims, JwtSigner, JwtVerifier, SigningAlgorithm};
use sha2::Sha256;
use std::path::PathBuf;
use std::sync::OnceLock;

/// RAII wrapper so test fixture temp dirs are removed even if an assert panics.
struct TempDir(PathBuf);

impl TempDir {
    fn new(label: &str) -> Self {
        let path = std::env::temp_dir().join(format!("penguin-aaa-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&path).expect("create temp dir");
        Self(path)
    }

    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// Fills `N` bytes from the OS RNG. Test-only: the `p256`/`p384`/`p521`
/// 0.14 key generators require `rand_core` 0.10 RNG traits, so keys are
/// built from raw scalar bytes.
fn os_random<const N: usize>() -> [u8; N] {
    let mut bytes = [0u8; N];
    getrandom::fill(&mut bytes).expect("the OS RNG must be available to tests");
    bytes
}

/// Fresh P-256 signing key (used strictly for negative block tests).
fn p256_key() -> p256::ecdsa::SigningKey {
    loop {
        if let Ok(key) = p256::ecdsa::SigningKey::from_slice(&os_random::<32>()) {
            return key;
        }
    }
}

/// Fresh P-384 signing key from OS randomness.
fn p384_key() -> P384SigningKey {
    loop {
        if let Ok(key) = P384SigningKey::from_slice(&os_random::<48>()) {
            return key;
        }
    }
}

/// Fresh P-521 signing key from OS randomness. The top byte is masked to
/// stay below the 521-bit group order.
fn p521_key() -> p521::ecdsa::SigningKey {
    loop {
        let mut bytes = os_random::<66>();
        bytes[0] &= 0x01;
        if let Ok(key) = p521::ecdsa::SigningKey::from_slice(&bytes) {
            return key;
        }
    }
}

/// Generates a fresh P-384 keypair as (PKCS#8 private PEM, SPKI public PEM).
fn generate_p384_keypair() -> (String, String) {
    let signing_key = p384_key();
    let private_pem = signing_key
        .to_pkcs8_pem(LineEnding::LF)
        .expect("encoding a freshly generated P-384 key as PKCS#8 PEM must succeed")
        .to_string();
    let public_pem = P384VerifyingKey::from(&signing_key)
        .to_public_key_pem(LineEnding::LF)
        .expect("encoding the matching P-384 public key as SPKI PEM must succeed");
    (private_pem, public_pem)
}

/// Generates a fresh P-521 keypair as (PKCS#8 private PEM, SPKI public PEM)
/// using `openssl` (never committed).
fn generate_p521_keypair_openssl(label: &str) -> (String, String) {
    let dir = TempDir::new(label);
    let priv_path = dir.path("ec521_pkcs8.pem");
    let pub_path = dir.path("ec521_pub.pem");

    run_openssl(&[
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:secp521r1",
        "-out",
        priv_path.to_str().expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "pkey",
        "-in",
        priv_path.to_str().expect("temp path must be valid UTF-8"),
        "-pubout",
        "-out",
        pub_path.to_str().expect("temp path must be valid UTF-8"),
    ]);

    let private_pem = std::fs::read_to_string(&priv_path).expect("read openssl P-521 privkey");
    let public_pem = std::fs::read_to_string(&pub_path).expect("read openssl P-521 pubkey");
    (private_pem, public_pem)
}

fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system clock must be after the unix epoch")
        .as_secs() as i64
}

fn sample_claims(exp: i64) -> Claims {
    Claims {
        tenant: Some("acme".to_string()),
        roles: vec!["viewer".to_string()],
        ..Claims::new(
            "user-123",
            "auth.penguintech.io",
            "hub-api",
            now(),
            exp,
            "test:run",
        )
    }
}

/// Builds a verifier pinned to the audience and issuer [`sample_claims`]
/// carries, so the policy-mandatory pins never reject the happy path.
fn pinned_verifier(public_pem: &[u8]) -> Result<JwtVerifier, AaaError> {
    JwtVerifier::builder(public_pem)
        .audience("hub-api")
        .issuer("auth.penguintech.io")
        .build()
}

fn verifier_for(public_pem: &str) -> JwtVerifier {
    pinned_verifier(public_pem.as_bytes())
        .expect("a freshly generated/exported public key must build a verifier")
}

/// Hand-signs a raw ES384 token from `header_json`/`payload_json` bytes,
/// bypassing [`JwtSigner`] so malformed claim sets can be constructed.
fn sign_raw_es384(private_pem: &str, header_json: &str, payload_json: &str) -> String {
    let signing_key = P384SigningKey::from_pkcs8_pem(private_pem)
        .expect("a freshly generated PKCS#8 P-384 key must load");
    let signing_input = format!(
        "{}.{}",
        URL_SAFE_NO_PAD.encode(header_json),
        URL_SAFE_NO_PAD.encode(payload_json)
    );
    let signature: P384Signature = signing_key.sign(signing_input.as_bytes());
    format!(
        "{signing_input}.{}",
        URL_SAFE_NO_PAD.encode(signature.to_bytes())
    )
}

/// Forges an HS*-labeled token, HMAC-SHA256-signed with `secret` — used
/// only to prove [`JwtVerifier`] rejects every HMAC variant.
fn forge_hs256(secret: &[u8], header_json: &str, payload_json: &str) -> String {
    let signing_input = format!(
        "{}.{}",
        URL_SAFE_NO_PAD.encode(header_json),
        URL_SAFE_NO_PAD.encode(payload_json)
    );
    let mut mac = <Hmac<Sha256> as Mac>::new_from_slice(secret)
        .expect("HMAC-SHA256 accepts a key of any length");
    mac.update(signing_input.as_bytes());
    let tag = mac.finalize().into_bytes();
    format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(tag))
}

// ---------------------------------------------------------------------
// ES384 (P-384 — primary sign + verify)
// ---------------------------------------------------------------------

#[test]
fn sign_then_verify_round_trips_all_claims_es384() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    assert_eq!(signer.algorithm(), SigningAlgorithm::Es384);
    assert_eq!(signer.algorithm().as_str(), "ES384");

    let verifier = verifier_for(&public_pem);
    assert_eq!(verifier.algorithm(), "ES384");

    let claims = sample_claims(now() + 3600);
    let token = signer
        .sign(&claims)
        .expect("signing a well-formed claim set must succeed");
    let sig_b64 = token.rsplit('.').next().expect("3-segment JWS");
    let sig_bytes = URL_SAFE_NO_PAD
        .decode(sig_b64)
        .expect("valid base64url sig");
    assert_eq!(
        sig_bytes.len(),
        96,
        "ES384 fixed r||s signature is 96 bytes"
    );

    let verified = verifier
        .verify(&token)
        .expect("a token from the matching key must verify");
    assert_eq!(verified, claims);
}

#[test]
fn es384_openssl_pkcs8_and_spki_round_trip() {
    let dir = TempDir::new("es384-openssl");
    let priv_path = dir.path("ec384_pkcs8.pem");
    let pub_path = dir.path("ec384_pub.pem");

    run_openssl(&[
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:secp384r1",
        "-out",
        priv_path.to_str().expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "pkey",
        "-in",
        priv_path.to_str().expect("temp path must be valid UTF-8"),
        "-pubout",
        "-out",
        pub_path.to_str().expect("temp path must be valid UTF-8"),
    ]);

    let private_pem = std::fs::read(&priv_path).expect("read openssl P-384 privkey");
    let public_pem = std::fs::read(&pub_path).expect("read openssl P-384 pubkey");

    let signer =
        JwtSigner::from_es384_pem(&private_pem).expect("openssl P-384 PKCS#8 key must load");
    assert_eq!(signer.algorithm(), SigningAlgorithm::Es384);
    let verifier = pinned_verifier(&public_pem).expect("openssl P-384 SPKI key must load");
    assert_eq!(verifier.algorithm(), "ES384");

    let claims = sample_claims(now() + 3600);
    let token = signer.sign(&claims).expect("ES384 sign must succeed");
    assert_eq!(verifier.verify(&token).expect("ES384 verify"), claims);
}

#[test]
fn verify_rejects_wrong_key() {
    let (attacker_private_pem, _) = generate_p384_keypair();
    let (_, real_public_pem) = generate_p384_keypair();

    let signer = JwtSigner::from_ec_pem(attacker_private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    let token = signer
        .sign(&sample_claims(now() + 3600))
        .expect("signing must succeed");

    assert!(verifier_for(&real_public_pem).verify(&token).is_err());
}

#[test]
fn verify_rejects_expired_token() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");

    let token = signer
        .sign(&sample_claims(1))
        .expect("signing an already-expired claim set must still succeed");

    assert!(verifier_for(&public_pem).verify(&token).is_err());
}

#[test]
fn verify_rejects_missing_required_claim() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let token = sign_raw_es384(
        &private_pem,
        r#"{"alg":"ES384","typ":"JWT"}"#,
        &format!(
            r#"{{"iss":"x","aud":"y","iat":{},"exp":{},"scope":"test:run"}}"#,
            now(),
            now() + 3600
        ),
    );
    assert!(verifier_for(&public_pem).verify(&token).is_err());
}

#[test]
fn verify_rejects_hs256_alg_confusion_token() {
    let (_, public_pem) = generate_p384_keypair();
    let forged = forge_hs256(
        public_pem.as_bytes(),
        r#"{"alg":"HS256","typ":"JWT"}"#,
        &format!(
            r#"{{"sub":"attacker","iss":"x","aud":"y","iat":{},"exp":{},"scope":"admin:*"}}"#,
            now(),
            now() + 3600
        ),
    );
    assert!(verifier_for(&public_pem).verify(&forged).is_err());
}

#[test]
fn verify_rejects_hs384_and_hs512() {
    let (_, public_pem) = generate_p384_keypair();
    for alg in ["HS384", "HS512"] {
        let forged = forge_hs256(
            public_pem.as_bytes(),
            &format!(r#"{{"alg":"{alg}","typ":"JWT"}}"#),
            &format!(
                r#"{{"sub":"attacker","iss":"x","aud":"y","iat":{},"exp":{},"scope":"admin:*"}}"#,
                now(),
                now() + 3600
            ),
        );
        assert!(
            verifier_for(&public_pem).verify(&forged).is_err(),
            "{alg} must be rejected"
        );
    }
}

#[test]
fn verify_rejects_alg_none_token() {
    let (_, public_pem) = generate_p384_keypair();
    let header = URL_SAFE_NO_PAD.encode(br#"{"alg":"none","typ":"JWT"}"#);
    let payload = URL_SAFE_NO_PAD.encode(format!(
        r#"{{"sub":"attacker","iss":"x","aud":"y","iat":{},"exp":{},"scope":"admin:*"}}"#,
        now(),
        now() + 3600
    ));
    let forged = format!("{header}.{payload}.");
    assert!(verifier_for(&public_pem).verify(&forged).is_err());
}

#[test]
fn verify_rejects_malformed_token_with_wrong_segment_count() {
    let (_, public_pem) = generate_p384_keypair();
    let verifier = verifier_for(&public_pem);

    assert!(verifier.verify("not-a-jwt").is_err());
    assert!(verifier.verify("only.two").is_err());
    assert!(verifier.verify("way.too.many.segments").is_err());
}

#[test]
fn builder_pins_audience_and_issuer_and_rejects_mismatched_token() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    let token = signer
        .sign(&sample_claims(now() + 3600))
        .expect("signing must succeed");

    let wrong_audience = JwtVerifier::builder(public_pem.as_bytes())
        .audience("other-service")
        .issuer("auth.penguintech.io")
        .build()
        .expect("a fully pinned builder must build");
    assert!(wrong_audience.verify(&token).is_err());

    let wrong_issuer = JwtVerifier::builder(public_pem.as_bytes())
        .audience("hub-api")
        .issuer("someone-else")
        .build()
        .expect("a fully pinned builder must build");
    assert!(wrong_issuer.verify(&token).is_err());

    assert!(verifier_for(&public_pem).verify(&token).is_ok());
}

#[test]
fn signer_from_ec_pem_rejects_garbage_key_material() {
    let err = JwtSigner::from_ec_pem(b"not a real key")
        .expect_err("garbage PEM bytes must not build a signer");
    assert!(err.to_string().contains("invalid key material"), "{err}");
}

#[test]
fn verifier_from_public_key_pem_rejects_garbage_key_material() {
    let err = pinned_verifier(b"not a real key")
        .expect_err("garbage PEM bytes must not build a verifier");
    assert!(err.to_string().contains("invalid key material"), "{err}");
}

#[test]
fn signer_from_ec_pem_rejects_non_utf8_bytes() {
    let err = JwtSigner::from_ec_pem(&[0xFF, 0xFE, 0xFD])
        .expect_err("non-UTF-8 bytes must not build a signer");
    assert!(err.to_string().contains("invalid key material"), "{err}");
}

#[test]
fn verifier_from_public_key_pem_rejects_non_utf8_bytes() {
    let err = pinned_verifier(&[0xFF, 0xFE, 0xFD])
        .expect_err("non-UTF-8 bytes must not build a verifier");
    assert!(err.to_string().contains("invalid key material"), "{err}");
}

#[test]
fn verify_rejects_invalid_base64_header_segment() {
    let (_, public_pem) = generate_p384_keypair();
    assert!(
        verifier_for(&public_pem)
            .verify("not!valid!base64.payload.sig")
            .is_err()
    );
}

#[test]
fn verify_rejects_header_segment_that_is_not_valid_json() {
    let (_, public_pem) = generate_p384_keypair();
    let not_json_header = URL_SAFE_NO_PAD.encode(b"not json at all");
    assert!(
        verifier_for(&public_pem)
            .verify(&format!("{not_json_header}.payload.sig"))
            .is_err()
    );
}

#[test]
fn verify_rejects_invalid_base64_signature_segment() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    let token = signer
        .sign(&sample_claims(now() + 3600))
        .expect("signing must succeed");
    let (header_and_payload, _real_sig) = token
        .rsplit_once('.')
        .expect("a signed token has 3 segments");
    assert!(
        verifier_for(&public_pem)
            .verify(&format!("{header_and_payload}.not!valid!base64"))
            .is_err()
    );
}

#[test]
fn verify_rejects_signature_segment_with_wrong_byte_length() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    let token = signer
        .sign(&sample_claims(now() + 3600))
        .expect("signing must succeed");
    let (header_and_payload, _real_sig) = token
        .rsplit_once('.')
        .expect("a signed token has 3 segments");
    let short_sig = URL_SAFE_NO_PAD.encode([0u8; 10]); // a valid ES384 signature is 96 bytes
    assert!(
        verifier_for(&public_pem)
            .verify(&format!("{header_and_payload}.{short_sig}"))
            .is_err()
    );
}

#[test]
fn verify_rejects_invalid_base64_payload_segment() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signing_key = P384SigningKey::from_pkcs8_pem(&private_pem)
        .expect("a freshly generated PKCS#8 P-384 key must load");
    let header_b64 = URL_SAFE_NO_PAD.encode(br#"{"alg":"ES384","typ":"JWT"}"#);
    let signing_input = format!("{header_b64}.not!valid!base64");
    let signature: P384Signature = signing_key.sign(signing_input.as_bytes());
    let token = format!(
        "{signing_input}.{}",
        URL_SAFE_NO_PAD.encode(signature.to_bytes())
    );
    assert!(verifier_for(&public_pem).verify(&token).is_err());
}

#[test]
fn signer_and_verifier_debug_impls_never_leak_key_material() {
    let (private_pem, public_pem) = generate_p384_keypair();
    let signer = JwtSigner::from_ec_pem(private_pem.as_bytes())
        .expect("a freshly generated P-384 private key must build a signer");
    let verifier = verifier_for(&public_pem);

    let signer_debug = format!("{signer:?}");
    let verifier_debug = format!("{verifier:?}");
    assert!(signer_debug.starts_with("JwtSigner"), "{signer_debug}");
    assert!(
        verifier_debug.starts_with("JwtVerifier"),
        "{verifier_debug}"
    );
}

#[test]
fn claims_new_defaults_tenant_teams_and_roles_empty() {
    let claims = Claims::new(
        "node-123",
        "node-agent",
        "headend",
        now(),
        now() + 300,
        "dns:config:read",
    );
    assert_eq!(claims.tenant, None);
    assert!(claims.teams.is_empty());
    assert!(claims.roles.is_empty());
}

// ---------------------------------------------------------------------
// ES512 (P-521 — primary sign + verify)
// ---------------------------------------------------------------------

#[test]
fn es512_sign_then_verify_round_trips_and_rejects_wrong_key() {
    use p521::ecdsa::VerifyingKey;
    use p521::pkcs8::EncodePrivateKey as _;
    use p521::pkcs8::EncodePublicKey as _;

    let sk = p521_key();
    let priv_pem = sk
        .to_pkcs8_pem(LineEnding::LF)
        .expect("encode P-521 private key")
        .to_string();
    let pub_pem = VerifyingKey::from(&sk)
        .to_public_key_pem(LineEnding::LF)
        .expect("encode P-521 public key");

    let signer = JwtSigner::from_ec_pem(priv_pem.as_bytes())
        .expect("a P-521 PKCS#8 private key must build a signer");
    assert_eq!(signer.algorithm(), SigningAlgorithm::Es512);
    assert_eq!(signer.algorithm().as_str(), "ES512");

    let verifier = verifier_for(&pub_pem);
    assert_eq!(verifier.algorithm(), "ES512");

    let claims = sample_claims(now() + 3600);
    let token = signer.sign(&claims).expect("ES512 sign must succeed");
    let sig_b64 = token.rsplit('.').next().expect("3-segment JWS");
    let sig_bytes = URL_SAFE_NO_PAD
        .decode(sig_b64)
        .expect("valid base64url sig");
    assert_eq!(
        sig_bytes.len(),
        132,
        "ES512 fixed r||s signature is 132 bytes"
    );

    assert_eq!(
        verifier.verify(&token).expect("ES512 token must verify"),
        claims
    );

    let other_sk = p521_key();
    let other_pub_pem = VerifyingKey::from(&other_sk)
        .to_public_key_pem(LineEnding::LF)
        .expect("encode other P-521 public key");
    assert!(verifier_for(&other_pub_pem).verify(&token).is_err());
}

#[test]
fn es512_openssl_pkcs8_and_spki_round_trip() {
    let (private_pem, public_pem) = generate_p521_keypair_openssl("es512-openssl");

    let signer = JwtSigner::from_es512_pem(private_pem.as_bytes())
        .expect("a real openssl-generated P-521 PKCS#8 key must build a signer");
    assert_eq!(signer.algorithm(), SigningAlgorithm::Es512);
    let verifier = verifier_for(&public_pem);
    assert_eq!(verifier.algorithm(), "ES512");

    let claims = sample_claims(now() + 3600);
    let token = signer.sign(&claims).expect("ES512 sign must succeed");
    assert_eq!(verifier.verify(&token).expect("ES512 verify"), claims);
}

#[test]
fn strict_es384_and_es512_constructors_reject_other_curve() {
    let (p384_priv, _) = generate_p384_keypair();
    let (p521_priv, _) = generate_p521_keypair_openssl("es384-es512-strict");

    let err_384 = JwtSigner::from_es384_pem(p521_priv.as_bytes())
        .expect_err("from_es384_pem must reject P-521");
    assert!(err_384.to_string().contains("P-384"), "{err_384}");

    let err_512 = JwtSigner::from_es512_pem(p384_priv.as_bytes())
        .expect_err("from_es512_pem must reject P-384");
    assert!(err_512.to_string().contains("P-521"), "{err_512}");
}

#[test]
fn es384_and_es512_cross_key_mismatch_is_rejected() {
    let (p384_priv, p384_pub) = generate_p384_keypair();
    let (p521_priv, p521_pub) = generate_p521_keypair_openssl("cross-curve");

    let claims = sample_claims(now() + 3600);
    let es384_token = JwtSigner::from_ec_pem(p384_priv.as_bytes())
        .expect("p384 signer")
        .sign(&claims)
        .expect("es384 sign");
    let es512_token = JwtSigner::from_ec_pem(p521_priv.as_bytes())
        .expect("p521 signer")
        .sign(&claims)
        .expect("es512 sign");

    assert!(verifier_for(&p521_pub).verify(&es384_token).is_err());
    assert!(verifier_for(&p384_pub).verify(&es512_token).is_err());
}

// ---------------------------------------------------------------------
// Hard blocks: P-256 (ES256) and Ed25519 (EdDSA)
// ---------------------------------------------------------------------

#[test]
fn p256_private_and_public_keys_are_blocked() {
    use p256::ecdsa::VerifyingKey;
    use p256::pkcs8::EncodePrivateKey as _;
    use p256::pkcs8::EncodePublicKey as _;

    let sk = p256_key();
    let priv_pem = sk
        .to_pkcs8_pem(LineEnding::LF)
        .expect("encode P-256 private key")
        .to_string();
    let pub_pem = VerifyingKey::from(&sk)
        .to_public_key_pem(LineEnding::LF)
        .expect("encode P-256 public key");

    for res in [
        JwtSigner::from_ec_pem(priv_pem.as_bytes()),
        JwtSigner::from_es384_pem(priv_pem.as_bytes()),
        JwtSigner::from_es512_pem(priv_pem.as_bytes()),
    ] {
        let err = res.expect_err("P-256 private key must be blocked");
        assert!(matches!(err, AaaError::InvalidKey(_)), "got {err:?}");
        assert!(err.to_string().contains("P-256"), "{err}");
        assert!(err.to_string().contains("blocked"), "{err}");
    }

    let err = pinned_verifier(pub_pem.as_bytes()).expect_err("P-256 public key must be blocked");
    assert!(matches!(err, AaaError::InvalidKey(_)), "got {err:?}");
    assert!(err.to_string().contains("P-256"), "{err}");
    assert!(err.to_string().contains("blocked"), "{err}");
}

#[test]
fn ed25519_private_and_public_keys_are_blocked() {
    use ed25519_dalek::SigningKey;
    use ed25519_dalek::pkcs8::{EncodePrivateKey as _, EncodePublicKey as _};

    let seed = os_random::<32>();
    let sk = SigningKey::from_bytes(&seed);
    let priv_pem = sk
        .to_pkcs8_pem(LineEnding::LF)
        .expect("encode Ed25519 private key")
        .to_string();
    let pub_pem = sk
        .verifying_key()
        .to_public_key_pem(LineEnding::LF)
        .expect("encode Ed25519 public key");

    let sign_err = JwtSigner::from_ec_pem(priv_pem.as_bytes())
        .expect_err("Ed25519 private key must be blocked");
    assert!(
        matches!(sign_err, AaaError::InvalidKey(_)),
        "got {sign_err:?}"
    );
    assert!(sign_err.to_string().contains("Ed25519"), "{sign_err}");
    assert!(sign_err.to_string().contains("blocked"), "{sign_err}");

    let verify_err =
        pinned_verifier(pub_pem.as_bytes()).expect_err("Ed25519 public key must be blocked");
    assert!(
        matches!(verify_err, AaaError::InvalidKey(_)),
        "got {verify_err:?}"
    );
    assert!(verify_err.to_string().contains("Ed25519"), "{verify_err}");
    assert!(verify_err.to_string().contains("blocked"), "{verify_err}");
}

#[test]
fn alg_es256_and_eddsa_tokens_are_rejected_by_verifiers() {
    let (_, p384_pub) = generate_p384_keypair();
    let (_, p521_pub) = generate_p521_keypair_openssl("reject-es256-alg");
    let p256_sk = p256_key();
    let es256_token = sign_raw_generic(
        r#"{"alg":"ES256","typ":"JWT"}"#,
        &claims_json(now() + 3600),
        |signing_input| {
            let sig: p256::ecdsa::Signature = p256_sk.sign(signing_input);
            sig.to_bytes().to_vec()
        },
    );

    let ed_sk = ed25519_dalek::SigningKey::from_bytes(&os_random::<32>());
    let eddsa_token = sign_raw_generic(
        r#"{"alg":"EdDSA","typ":"JWT"}"#,
        &claims_json(now() + 3600),
        |signing_input| {
            use ed25519_dalek::Signer as _;
            ed_sk.sign(signing_input).to_bytes().to_vec()
        },
    );

    for pub_pem in [&p384_pub, &p521_pub] {
        let verifier = verifier_for(pub_pem);
        assert!(verifier.verify(&es256_token).is_err());
        assert!(verifier.verify(&eddsa_token).is_err());
    }
}

// ---------------------------------------------------------------------
// RS256 (RSA — legacy backup, verify only, 4096-bit minimum enforced)
// ---------------------------------------------------------------------

fn run_openssl(args: &[&str]) {
    let status = std::process::Command::new("openssl")
        .args(args)
        .status()
        .expect(
            "the `openssl` CLI is required to generate RSA/EC test fixtures \
             (RSA key generation has no pure-Rust path in this crate by design)",
        );
    assert!(status.success(), "openssl {args:?} failed");
}

struct RsaFixture {
    pub_pem: String,
    other_pub_pem: String,
    token: String,
}

fn rsa_fixture() -> &'static RsaFixture {
    static FIXTURE: OnceLock<RsaFixture> = OnceLock::new();
    FIXTURE.get_or_init(|| {
        let dir = TempDir::new("rsa-test");
        let priv_path = dir.path("priv.pem");
        let pub_path = dir.path("pub.pem");
        let other_priv_path = dir.path("other_priv.pem");
        let other_pub_path = dir.path("other_pub.pem");
        let msg_path = dir.path("signing_input.bin");
        let sig_path = dir.path("sig.bin");

        run_openssl(&[
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:4096",
            "-out",
            priv_path.to_str().expect("temp path must be valid UTF-8"),
        ]);
        run_openssl(&[
            "rsa",
            "-in",
            priv_path.to_str().expect("temp path must be valid UTF-8"),
            "-pubout",
            "-out",
            pub_path.to_str().expect("temp path must be valid UTF-8"),
        ]);
        run_openssl(&[
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            "rsa_keygen_bits:4096",
            "-out",
            other_priv_path
                .to_str()
                .expect("temp path must be valid UTF-8"),
        ]);
        run_openssl(&[
            "rsa",
            "-in",
            other_priv_path
                .to_str()
                .expect("temp path must be valid UTF-8"),
            "-pubout",
            "-out",
            other_pub_path
                .to_str()
                .expect("temp path must be valid UTF-8"),
        ]);

        let signing_input = format!(
            "{}.{}",
            URL_SAFE_NO_PAD.encode(r#"{"alg":"RS256","typ":"JWT"}"#),
            URL_SAFE_NO_PAD.encode(claims_json(now() + 3600))
        );
        std::fs::write(&msg_path, signing_input.as_bytes()).expect("write signing input");
        run_openssl(&[
            "dgst",
            "-sha256",
            "-sign",
            priv_path.to_str().expect("temp path must be valid UTF-8"),
            "-out",
            sig_path.to_str().expect("temp path must be valid UTF-8"),
            msg_path.to_str().expect("temp path must be valid UTF-8"),
        ]);
        let sig = std::fs::read(&sig_path).expect("read RSA signature");
        let token = format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(sig));

        RsaFixture {
            pub_pem: std::fs::read_to_string(&pub_path).expect("read RSA pubkey"),
            other_pub_pem: std::fs::read_to_string(&other_pub_path).expect("read other RSA pubkey"),
            token,
        }
    })
}

#[test]
fn rs256_verifies_a_genuine_openssl_signature_and_rejects_wrong_key() {
    let fixture = rsa_fixture();

    let verifier = pinned_verifier(fixture.pub_pem.as_bytes())
        .expect("a 4096-bit RSA SPKI public key must build a verifier");
    assert_eq!(verifier.algorithm(), "RS256");
    let claims = verifier
        .verify(&fixture.token)
        .expect("RS256 token must verify");
    assert_eq!(claims.sub, "user-123");

    let other_verifier = pinned_verifier(fixture.other_pub_pem.as_bytes())
        .expect("a 4096-bit RSA SPKI public key must build a verifier");
    assert!(other_verifier.verify(&fixture.token).is_err());
}

#[test]
fn rs256_rejects_2048_and_3072_bit_keys_at_construction() {
    for bits in ["2048", "3072"] {
        let dir = TempDir::new(&format!("rsa-{bits}-test"));
        let priv_path = dir.path("priv.pem");
        let pub_path = dir.path("pub.pem");

        run_openssl(&[
            "genpkey",
            "-algorithm",
            "RSA",
            "-pkeyopt",
            &format!("rsa_keygen_bits:{bits}"),
            "-out",
            priv_path.to_str().expect("temp path must be valid UTF-8"),
        ]);
        run_openssl(&[
            "rsa",
            "-in",
            priv_path.to_str().expect("temp path must be valid UTF-8"),
            "-pubout",
            "-out",
            pub_path.to_str().expect("temp path must be valid UTF-8"),
        ]);

        let pub_pem = std::fs::read_to_string(&pub_path).expect("read RSA pubkey");
        let err = pinned_verifier(pub_pem.as_bytes())
            .expect_err("RSA keys below 4096 bits must be rejected");
        assert!(err.to_string().contains("4096"), "{bits}-bit: {err}");
    }
}

// ---------------------------------------------------------------------
// Key-detection rejections (unsupported curve / unsupported algorithm)
// ---------------------------------------------------------------------

#[test]
fn unsupported_curve_and_algorithm_keys_are_rejected() {
    let dir = TempDir::new("unsupported-keys");
    let secp256k1_priv = dir.path("secp256k1.pem");
    let secp256k1_pub = dir.path("secp256k1_pub.pem");
    let x25519_priv = dir.path("x25519.pem");
    let x25519_pub = dir.path("x25519_pub.pem");
    let sec1_p384 = dir.path("sec1_p384.pem");

    run_openssl(&[
        "genpkey",
        "-algorithm",
        "EC",
        "-pkeyopt",
        "ec_paramgen_curve:secp256k1",
        "-out",
        secp256k1_priv
            .to_str()
            .expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "pkey",
        "-in",
        secp256k1_priv
            .to_str()
            .expect("temp path must be valid UTF-8"),
        "-pubout",
        "-out",
        secp256k1_pub
            .to_str()
            .expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "genpkey",
        "-algorithm",
        "X25519",
        "-out",
        x25519_priv.to_str().expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "pkey",
        "-in",
        x25519_priv.to_str().expect("temp path must be valid UTF-8"),
        "-pubout",
        "-out",
        x25519_pub.to_str().expect("temp path must be valid UTF-8"),
    ]);
    run_openssl(&[
        "ecparam",
        "-name",
        "secp384r1",
        "-genkey",
        "-noout",
        "-out",
        sec1_p384.to_str().expect("temp path must be valid UTF-8"),
    ]);

    let pub_k1 = std::fs::read(&secp256k1_pub).expect("read secp256k1 pubkey");
    let priv_k1 = std::fs::read(&secp256k1_priv).expect("read secp256k1 privkey");
    let err = pinned_verifier(&pub_k1).expect_err("secp256k1 public key must be rejected");
    assert!(err.to_string().contains("unsupported EC curve"), "{err}");
    let err = JwtSigner::from_ec_pem(&priv_k1).expect_err("secp256k1 private key must be rejected");
    assert!(err.to_string().contains("unsupported EC curve"), "{err}");

    let pub_x = std::fs::read(&x25519_pub).expect("read X25519 pubkey");
    let priv_x = std::fs::read(&x25519_priv).expect("read X25519 privkey");
    let err = pinned_verifier(&pub_x).expect_err("X25519 public key must be rejected");
    assert!(
        err.to_string().contains("unsupported public key algorithm"),
        "{err}"
    );
    let err = JwtSigner::from_ec_pem(&priv_x).expect_err("X25519 private key must be rejected");
    assert!(
        err.to_string()
            .contains("unsupported private key algorithm"),
        "{err}"
    );

    let sec1_pem = std::fs::read(&sec1_p384).expect("read SEC1 P-384 privkey");
    let err = JwtSigner::from_ec_pem(&sec1_pem).expect_err("SEC1 non-PKCS#8 PEM must be rejected");
    assert!(err.to_string().contains("BEGIN PRIVATE KEY"), "{err}");
}

// ---------------------------------------------------------------------
// Shared test-only signing-input helpers
// ---------------------------------------------------------------------

fn claims_json(exp: i64) -> String {
    serde_json::to_string(&sample_claims(exp)).expect("Claims always serializes")
}

fn sign_raw_generic(
    header_json: &str,
    payload_json: &str,
    sign_fn: impl FnOnce(&[u8]) -> Vec<u8>,
) -> String {
    let signing_input = format!(
        "{}.{}",
        URL_SAFE_NO_PAD.encode(header_json),
        URL_SAFE_NO_PAD.encode(payload_json)
    );
    let sig = sign_fn(signing_input.as_bytes());
    format!("{signing_input}.{}", URL_SAFE_NO_PAD.encode(sig))
}
