//! SPKI public-key and PKCS#8 private-key parsing and algorithm
//! auto-detection for [`crate::JwtVerifier`] and [`crate::JwtSigner`].
//!
//! Extracts the raw key bytes `aws-lc-rs`/`p521` need directly from an
//! SPKI-wrapped PEM public key, and identifies which of the three accepted
//! JWS algorithms (`ES384`/`ES512`/`RS256`) the key corresponds to from
//! its `AlgorithmIdentifier` OID — and, for EC keys, the named-curve
//! parameter OID — never from caller-supplied configuration. ECC curves
//! at or below 256 bits (`P-256`/`ES256` and `Ed25519`/`EdDSA`) are
//! explicitly rejected on both public and private keys.

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use der::asn1::{AnyRef, ObjectIdentifier, OctetStringRef, UintRef};
use der::{Decode, Reader};
use spki::{AlgorithmIdentifierRef, SubjectPublicKeyInfoRef};

use crate::error::AaaError;

const OID_EC_PUBLIC_KEY: &str = "1.2.840.10045.2.1";
const OID_P256: &str = "1.2.840.10045.3.1.7";
const OID_P384: &str = "1.3.132.0.34";
const OID_P521: &str = "1.3.132.0.35";
const OID_ED25519: &str = "1.3.101.112";
const OID_RSA_ENCRYPTION: &str = "1.2.840.113549.1.1.1";

const MSG_P256_BLOCKED: &str = "EC P-256 (ES256) is blocked: ECC curves at or below P-256 are \
                               compromised; use P-384 (ES384) or P-521 (ES512)";
const MSG_ED25519_BLOCKED: &str = "Ed25519 (EdDSA) is blocked: ECC curves at or below 256 bits are \
                                   compromised; use P-384 (ES384) or P-521 (ES512)";

/// Minimum RSA modulus size this crate accepts for `RS256` verification.
/// RSA is the *legacy* backup path only — 4096-bit is the platform's RSA
/// floor (see the crate README's crypto-backend policy). A key below this
/// is rejected at [`crate::JwtVerifierBuilder::build`] time, not deferred
/// to a per-token check.
pub const RSA_MIN_MODULUS_BITS: usize = 4096;

/// A public key identified as one of the three algorithms this crate
/// accepts, carrying the raw bytes the matching verification backend
/// needs (already extracted from the SPKI wrapper).
pub(crate) enum DetectedKey {
    /// ECDSA P-384 — raw uncompressed SEC1 point (`aws-lc-rs` format).
    Es384(Vec<u8>),
    /// ECDSA P-521 — raw uncompressed SEC1 point. Verified via the `p521`
    /// crate directly.
    Es512(Vec<u8>),
    /// RSA (legacy backup) — raw PKCS#1 `RSAPublicKey` DER; modulus bit
    /// length already validated `>= RSA_MIN_MODULUS_BITS`.
    Rs256(Vec<u8>),
}

/// A PKCS#8 EC private key identified as one of the two signing
/// algorithms this crate supports (`ES384`/`ES512`).
pub(crate) enum DetectedPrivateKey {
    /// ECDSA P-384 signing key.
    Es384(p384::ecdsa::SigningKey),
    /// ECDSA P-521 signing key.
    Es512(p521::ecdsa::SigningKey),
}

/// Minimal PKCS#1 `RSAPublicKey ::= SEQUENCE { modulus, publicExponent }`
/// shape — decoded only far enough to measure the modulus's byte length
/// for the 4096-bit-minimum check; the exponent is read (required to
/// consume the DER correctly) but otherwise unused.
struct RsaPublicKeyRef<'a> {
    modulus: UintRef<'a>,
}

impl<'a> Decode<'a> for RsaPublicKeyRef<'a> {
    fn decode<R: Reader<'a>>(reader: &mut R) -> der::Result<Self> {
        reader.sequence(|seq| {
            let modulus = UintRef::decode(seq)?;
            let _public_exponent = UintRef::decode(seq)?;
            Ok(Self { modulus })
        })
    }
}

/// Minimal PKCS#8 `PrivateKeyInfo` / RFC 5958 `OneAsymmetricKey` wrapper
/// decoded only far enough to inspect `privateKeyAlgorithm` and enforce
/// curve policy before delegating full key decoding to `p384`/`p521`.
struct PrivateKeyInfoRef<'a> {
    algorithm: AlgorithmIdentifierRef<'a>,
}

impl<'a> Decode<'a> for PrivateKeyInfoRef<'a> {
    fn decode<R: Reader<'a>>(reader: &mut R) -> der::Result<Self> {
        reader.sequence(|seq| {
            let _version = UintRef::decode(seq)?;
            let algorithm = AlgorithmIdentifierRef::decode(seq)?;
            let _private_key = OctetStringRef::decode(seq)?;
            // Consume optional trailing attributes [0] / publicKey [1] in
            // OneAsymmetricKey (v2) so `from_der` accepts valid v2 keys.
            while !seq.is_finished() {
                let _ = AnyRef::decode(seq)?;
            }
            Ok(Self { algorithm })
        })
    }
}

/// Strips PEM armor (`-----BEGIN <label>-----` / `-----END <label>-----`)
/// and base64 (standard, padded)-decodes the body. Generic across key
/// types so this crate can inspect the ASN.1 wrapper itself before
/// handing the DER to a typed decoder.
fn pem_to_der(pem: &str, label: &str) -> Result<Vec<u8>, AaaError> {
    let begin = format!("-----BEGIN {label}-----");
    let end = format!("-----END {label}-----");
    let lines: Vec<&str> = pem
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    let (Some(first), Some(last)) = (lines.first(), lines.last()) else {
        return Err(AaaError::InvalidKey("empty PEM".to_string()));
    };
    if lines.len() < 3 || *first != begin || *last != end {
        return Err(AaaError::InvalidKey(format!(
            "expected a single '{begin}' PEM block"
        )));
    }
    let inner = &lines[1..lines.len() - 1];
    if inner.iter().any(|l| l.starts_with("-----")) {
        return Err(AaaError::InvalidKey(format!(
            "PEM must contain exactly one {label} block"
        )));
    }
    let body: String = inner.concat();
    STANDARD
        .decode(body)
        .map_err(|e| AaaError::InvalidKey(format!("invalid PEM base64: {e}")))
}

/// Parses an SPKI-wrapped public key PEM and identifies which of the three
/// accepted algorithms (`ES384`/`ES512`/`RS256`) it corresponds to.
/// Explicitly blocks `P-256` (`ES256`) and `Ed25519` (`EdDSA`), and
/// rejects any other unsupported key type or RSA key under the 4096-bit
/// minimum with a descriptive [`AaaError::InvalidKey`].
pub(crate) fn detect(pem: &str) -> Result<DetectedKey, AaaError> {
    let der_bytes = pem_to_der(pem, "PUBLIC KEY")?;
    let spki = SubjectPublicKeyInfoRef::try_from(der_bytes.as_slice())
        .map_err(|e| AaaError::InvalidKey(format!("invalid SPKI DER: {e}")))?;
    let raw = spki.subject_public_key.raw_bytes().to_vec();

    if spki.algorithm.oid == ObjectIdentifier::new_unwrap(OID_EC_PUBLIC_KEY) {
        let curve_oid: ObjectIdentifier = spki
            .algorithm
            .parameters
            .ok_or_else(|| AaaError::InvalidKey("EC key missing curve parameters".to_string()))?
            .decode_as()
            .map_err(|e| AaaError::InvalidKey(format!("EC curve parameter not an OID: {e}")))?;
        if curve_oid == ObjectIdentifier::new_unwrap(OID_P256) {
            Err(AaaError::InvalidKey(MSG_P256_BLOCKED.to_string()))
        } else if curve_oid == ObjectIdentifier::new_unwrap(OID_P384) {
            Ok(DetectedKey::Es384(raw))
        } else if curve_oid == ObjectIdentifier::new_unwrap(OID_P521) {
            Ok(DetectedKey::Es512(raw))
        } else {
            Err(AaaError::InvalidKey(format!(
                "unsupported EC curve {curve_oid} (only P-384/P-521 accepted)"
            )))
        }
    } else if spki.algorithm.oid == ObjectIdentifier::new_unwrap(OID_ED25519) {
        Err(AaaError::InvalidKey(MSG_ED25519_BLOCKED.to_string()))
    } else if spki.algorithm.oid == ObjectIdentifier::new_unwrap(OID_RSA_ENCRYPTION) {
        // `from_der` decodes and then requires the input fully consumed
        // (rejects trailing data, equivalent to `SliceReader::finish`).
        let parsed = RsaPublicKeyRef::from_der(&raw)
            .map_err(|e| AaaError::InvalidKey(format!("invalid RSAPublicKey DER: {e}")))?;
        let bits = rsa_modulus_bits(parsed.modulus.as_bytes());
        if bits < RSA_MIN_MODULUS_BITS {
            return Err(AaaError::InvalidKey(format!(
                "RSA modulus is {bits} bits; this crate requires at least \
                 {RSA_MIN_MODULUS_BITS}-bit RSA keys (legacy RS256 backup policy)"
            )));
        }
        Ok(DetectedKey::Rs256(raw))
    } else {
        Err(AaaError::InvalidKey(format!(
            "unsupported public key algorithm {} (only ES384/ES512/RS256 accepted)",
            spki.algorithm.oid
        )))
    }
}

/// Parses a PKCS#8 `PRIVATE KEY` PEM (`OneAsymmetricKey`/`PrivateKeyInfo`)
/// to detect the elliptic curve and enforce ECC policy before constructing
/// a [`p384::ecdsa::SigningKey`] or [`p521::ecdsa::SigningKey`].
/// Explicitly rejects `P-256` (`ES256`) and `Ed25519` (`EdDSA`).
pub(crate) fn detect_private_ec_key(pem: &str) -> Result<DetectedPrivateKey, AaaError> {
    let der_bytes = pem_to_der(pem, "PRIVATE KEY")?;
    let info = PrivateKeyInfoRef::from_der(&der_bytes)
        .map_err(|e| AaaError::InvalidKey(format!("invalid PKCS#8 DER: {e}")))?;

    if info.algorithm.oid == ObjectIdentifier::new_unwrap(OID_EC_PUBLIC_KEY) {
        let curve_oid: ObjectIdentifier = info
            .algorithm
            .parameters
            .ok_or_else(|| AaaError::InvalidKey("EC key missing curve parameters".to_string()))?
            .decode_as()
            .map_err(|e| AaaError::InvalidKey(format!("EC curve parameter not an OID: {e}")))?;
        if curve_oid == ObjectIdentifier::new_unwrap(OID_P256) {
            Err(AaaError::InvalidKey(MSG_P256_BLOCKED.to_string()))
        } else if curve_oid == ObjectIdentifier::new_unwrap(OID_P384) {
            let signing_key =
                <p384::ecdsa::SigningKey as p384::pkcs8::DecodePrivateKey>::from_pkcs8_pem(pem)
                    .map_err(|e| AaaError::InvalidKey(e.to_string()))?;
            Ok(DetectedPrivateKey::Es384(signing_key))
        } else if curve_oid == ObjectIdentifier::new_unwrap(OID_P521) {
            let signing_key =
                <p521::ecdsa::SigningKey as p521::pkcs8::DecodePrivateKey>::from_pkcs8_pem(pem)
                    .map_err(|e| AaaError::InvalidKey(e.to_string()))?;
            Ok(DetectedPrivateKey::Es512(signing_key))
        } else {
            Err(AaaError::InvalidKey(format!(
                "unsupported EC curve {curve_oid} (only P-384/P-521 accepted)"
            )))
        }
    } else if info.algorithm.oid == ObjectIdentifier::new_unwrap(OID_ED25519) {
        Err(AaaError::InvalidKey(MSG_ED25519_BLOCKED.to_string()))
    } else {
        Err(AaaError::InvalidKey(format!(
            "unsupported private key algorithm {} (only ES384/ES512 accepted)",
            info.algorithm.oid
        )))
    }
}

/// Exact bit length of a big-endian unsigned integer (leading zero bits
/// of the first non-zero byte excluded).
fn rsa_modulus_bits(bytes: &[u8]) -> usize {
    let trimmed: &[u8] = match bytes.iter().position(|b| *b != 0) {
        Some(i) => &bytes[i..],
        None => return 0,
    };
    trimmed.len() * 8 - trimmed[0].leading_zeros() as usize
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bit_length_exact() {
        assert_eq!(rsa_modulus_bits(&[]), 0);
        assert_eq!(rsa_modulus_bits(&[0, 0]), 0);
        assert_eq!(rsa_modulus_bits(&[0x80, 0]), 16);
        assert_eq!(rsa_modulus_bits(&[0x01, 0]), 9);
        assert_eq!(rsa_modulus_bits(&[0, 0x7f]), 7);
    }

    #[test]
    fn pem_rejects_wrong_armor_and_multiple_blocks() {
        const BEGIN: &str = "-----BEGIN PUBLIC KEY-----";
        const END: &str = "-----END PUBLIC KEY-----";
        let one = format!("{BEGIN}\nAAAA\n{END}");
        let two = format!("{one}\n{one}");
        let cert = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----";
        assert!(pem_to_der("", "PUBLIC KEY").is_err());
        assert!(pem_to_der(cert, "PUBLIC KEY").is_err());
        assert!(pem_to_der(&two, "PUBLIC KEY").is_err());
        assert!(pem_to_der(&one, "PUBLIC KEY").is_ok());
        assert!(pem_to_der(&one, "PRIVATE KEY").is_err());
    }
}
