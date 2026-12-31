# penguin-aaa (Rust)

JWT signing and verification primitives shared across PenguinTech's Rust
services. Extracted from three independent reimplementations in the
`tobogganing` repository:

- `engines/testserver-rs/crates/core/src/auth.rs` — `JwtVerifier` (verify
  side).
- `agents/node-agent/crates/core/src/jwt.rs` — `MachineJwtSigner` (sign
  side).
- `services/hub-router-rs/crates/auth/` — `MachineJWTClient` (token
  exchange/refresh HTTP lifecycle; not yet consuming this crate).

## Algorithm policy (v0.3)

| Algorithm | Family | Role | Backend |
|---|---|---|---|
| `ES384` (NIST P-384) | Elliptic-curve — primary | **Sign + verify** | `p384` (sign), `aws-lc-rs` (verify) |
| `ES512` (NIST P-521) | Elliptic-curve — primary | **Sign + verify** | `p521` (sign + verify) |
| `RS256` (RSA, **4096-bit minimum**) | RSA — legacy backup | Verify only, for issuers that cannot yet sign P-384/P-521 | `aws-lc-rs` |
| `ES256` (P-256), `EdDSA` (Ed25519) | ECC ≤ 256 bits | **Hard-blocked (sign + verify)** | — |
| HMAC (`HS256`/`HS384`/`HS512`), `alg: none` | — | **Forbidden, unconditionally** | — |

- **`ES384` and `ES512` are the primary algorithms.** [`JwtSigner`] signs
  whichever of P-384 or P-521 the supplied PKCS#8 private key carries
  (`from_ec_pem`, `from_es384_pem`, `from_es512_pem`).
- **`P-256` (`ES256`) and `Ed25519` (`EdDSA`) are hard-blocked** on both
  private-key loading and public-key verification: ECC curves at or below
  256 bits are treated as compromised and return a descriptive
  `AaaError::InvalidKey`.
- **`RS256` (RSA-4096 minimum) is the verify-only legacy fallback.** This
  crate never mints an `RS256` token and rejects RSA-2048, RSA-3072, and
  any key below 4096 bits at [`JwtVerifierBuilder::build`] time.
- [`JwtVerifier`] is built from exactly one public key via
  [`JwtVerifier::builder`]; the accepted algorithm is *derived from the
  key's own type* (EC curve or RSA), never supplied by the caller. A
  token's declared `alg` must match what the key cryptographically is
  before signature verification is even attempted.
- [`Claims`] — the shared claim set: `sub`/`iss`/`aud`/`iat`/`exp`/`scope`
  are structurally required; `tenant`/`teams`/`roles` default to
  absent/empty for machine-to-machine tokens that don't carry them.
- Deprecated compatibility type aliases `Es256Signer`, `Es256Verifier`,
  and `Es256VerifierBuilder` remain exported temporarily pointing to
  [`JwtSigner`], [`JwtVerifier`], and [`JwtVerifierBuilder`] respectively
  (P-256/ES256 keys are still rejected at runtime).

## ML-DSA Roadmap

Post-quantum JWT signing and verification will adopt FIPS 204:

- **`ML-DSA-65`** (default, NIST Security Level 3, OID
  `2.16.840.1.101.3.4.3.18`)
- **`ML-DSA-87`** (NIST Security Level 5, OID
  `2.16.840.1.101.3.4.3.19`)

Both algorithms will be added once IETF JOSE PQC `alg` framing is
finalized and the Rust `ml-dsa` crate reaches `1.0`. Because
[`JwtSigner`] and [`JwtVerifier`] derive the algorithm from the parsed
key material, enabling `ML-DSA-65` and `ML-DSA-87` will require zero
breaking changes for callers. In the interim:

- `P-256` (`ES256`) and `Ed25519` (`EdDSA`) remain hard-blocked.
- `P-384` (`ES384`) and `P-521` (`ES512`) are the required primary
  sign/verify algorithms.
- `RSA-4096` (`RS256`) remains the verify-only legacy fallback.

## Crypto backend: no bundled multi-algorithm JWT crate or `ring`

This crate does **not** depend on `jsonwebtoken`, `jwt-simple`, `ring`, or
the RustCrypto `rsa` crate (RUSTSEC-2023-0071, Marvin Attack timing
sidechannel). JWS framing is implemented directly over:

- **`aws-lc-rs`** (`1.20.0`, default features only — no `bindgen`, `fips`,
  or `ssl`) covers `ES384` (P-384, `ECDSA_P384_SHA384_FIXED`) and `RS256`
  (RSA, `RSA_PKCS1_2048_8192_SHA256`) verification.
- **`p384`** (`0.14.0`) covers `ES384` signing (pure Rust, RFC 6979
  deterministic nonces, SHA-384 prehash).
- **`p521`** (`0.14.x`) covers `ES512` signing and verification (pure
  Rust, RFC 6979 deterministic nonces, SHA-512 prehash).
- **`spki`/`der`** parse SPKI public-key wrappers and PKCS#8
  `PrivateKeyInfo`/`OneAsymmetricKey` private-key wrappers to enforce
  curve and RSA modulus policy before delegating to typed decoders.

Neither `ring` nor `rsa` appears in `cargo tree`, and `cargo deny check`
carries no advisory ignores.

## Usage

```rust
use penguin_aaa::{Claims, JwtSigner, JwtVerifier, SigningAlgorithm};

let signer = JwtSigner::from_ec_pem(private_key_pem)?;
assert_eq!(signer.algorithm(), SigningAlgorithm::Es384);

// audience and issuer are mandatory; build() fails without them
let verifier = JwtVerifier::builder(public_key_pem)
    .audience("hub-api")
    .issuer("auth.penguintech.io")
    .build()?;
assert_eq!(verifier.algorithm(), "ES384");

let claims = Claims::new("node-123", "auth.penguintech.io", "hub-api", iat, exp, "dns:config:read");
let token = signer.sign(&claims)?;
let verified = verifier.verify(&token)?;
```

Accepting either a primary EC key (`ES384`/`ES512`) or a legacy `RSA-4096`
key from the same issuer is a caller-side concern — construct two
`JwtVerifier`s (one per key) and try each; this crate deliberately does
not orchestrate multi-key/JWKS resolution itself.

## Testing

```bash
cargo test
```

The `openssl` CLI is used by integration tests to generate fresh,
throwaway P-384, P-521, RSA-2048/3072/4096, secp256k1, and X25519 key
fixtures at test time (never committed). Requires `openssl` on `PATH`.
