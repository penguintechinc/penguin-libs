// Copyright 2026 Penguin Tech Inc
// SPDX-License-Identifier: MPL-2.0

//! Kick webhook signature verification — fail-closed RSA-SHA256 (official Kick
//! public API webhook scheme per `waddles` `kick_webhook.rs`) and constant-time
//! HMAC-SHA256 verification.

use std::collections::HashMap;
use std::time::Duration;

use base64::Engine as _;
use hmac::{Hmac, Mac};
use sha2::Sha256;
use subtle::ConstantTimeEq;
use time::format_description::well_known::Rfc3339;
use time::OffsetDateTime;

/// Official Kick public-key endpoint (`GET https://api.kick.com/public/v1/public-key`).
pub const PUBLIC_KEY_URL: &str = "https://api.kick.com/public/v1/public-key";

/// `Kick-Event-Message-Id` header name.
pub const HEADER_MESSAGE_ID: &str = "Kick-Event-Message-Id";
/// `Kick-Event-Message-Timestamp` header name.
pub const HEADER_TIMESTAMP: &str = "Kick-Event-Message-Timestamp";
/// `Kick-Event-Signature` header name (base64 RSA PKCS#1 v1.5 / SHA-256).
pub const HEADER_SIGNATURE: &str = "Kick-Event-Signature";
/// Legacy `X-Kick-Signature` HMAC-SHA256 header name.
pub const HEADER_HMAC_SIGNATURE: &str = "X-Kick-Signature";

/// Default webhook timestamp tolerance window (300s).
pub const DEFAULT_REPLAY_WINDOW: Duration = Duration::from_secs(300);

type HmacSha256 = Hmac<Sha256>;

fn get_header<'a>(headers: &'a HashMap<String, String>, name: &str) -> Option<&'a str> {
    if let Some(value) = headers.get(name) {
        return Some(value.as_str());
    }
    headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v.as_str())
}

fn constant_time_str_eq(expected: &str, actual: &str) -> bool {
    let expected_bytes = expected.as_bytes();
    let actual_bytes = actual.as_bytes();
    if expected_bytes.len() != actual_bytes.len() {
        let dummy = vec![0u8; expected_bytes.len()];
        let _ = dummy.ct_eq(&dummy);
        return false;
    }
    expected_bytes.ct_eq(actual_bytes).into()
}

/// Verify a Kick HMAC-SHA256 webhook signature over raw `body` bytes in
/// constant time. Accepts either raw hex or `sha256=<hex>`. Fails closed on
/// empty `secret` or empty signature.
#[must_use]
pub fn verify_hmac_signature(secret: &[u8], body: &[u8], signature_header: &str) -> bool {
    if secret.is_empty() || signature_header.is_empty() {
        return false;
    }
    let Ok(mut mac) = HmacSha256::new_from_slice(secret) else {
        return false;
    };
    mac.update(body);
    let expected_hex = hex::encode(mac.finalize().into_bytes());
    let actual_hex = signature_header
        .strip_prefix("sha256=")
        .unwrap_or(signature_header)
        .to_ascii_lowercase();
    constant_time_str_eq(&expected_hex, &actual_hex)
}

/// Verify a Kick webhook request from its headers using HMAC-SHA256
/// (`X-Kick-Signature`, ASCII case-insensitive). Fails closed on empty secret
/// or missing header.
#[must_use]
pub fn verify_signature(secret: &str, headers: &HashMap<String, String>, body: &[u8]) -> bool {
    if secret.is_empty() {
        return false;
    }
    let Some(sig) = get_header(headers, HEADER_HMAC_SIGNATURE) else {
        return false;
    };
    verify_hmac_signature(secret.as_bytes(), body, sig)
}

/// DER TLV reader: returns `(tag, content, rest)`.
fn tlv(buf: &[u8]) -> Option<(u8, &[u8], &[u8])> {
    let (&tag, rest) = buf.split_first()?;
    let (&l0, rest) = rest.split_first()?;
    let (len, rest) = if l0 < 0x80 {
        (usize::from(l0), rest)
    } else {
        let n = usize::from(l0 & 0x7f);
        if n == 0 || n > 4 || rest.len() < n {
            return None;
        }
        let len = rest[..n]
            .iter()
            .fold(0usize, |a, b| (a << 8) | usize::from(*b));
        (len, &rest[n..])
    };
    if rest.len() < len {
        return None;
    }
    Some((tag, &rest[..len], &rest[len..]))
}

/// DER of `rsaEncryption` AlgorithmIdentifier OID `1.2.840.113549.1.1.1`.
const OID_RSA: [u8; 9] = [0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01];

/// Extract PKCS#1 `RSAPublicKey` DER from PEM (`PUBLIC KEY` or `RSA PUBLIC KEY`).
fn public_key_pkcs1(pem: &str) -> Option<Vec<u8>> {
    let text = pem.trim();
    if text.is_empty() {
        return None;
    }
    let body: String = if text.starts_with("-----BEGIN") {
        let mut lines = text.lines().map(str::trim);
        let begin = lines.next()?;
        if begin != "-----BEGIN PUBLIC KEY-----" && begin != "-----BEGIN RSA PUBLIC KEY-----" {
            return None;
        }
        lines.take_while(|l| !l.starts_with("-----END")).collect()
    } else {
        text.split_whitespace().collect()
    };
    let der = base64::engine::general_purpose::STANDARD
        .decode(body)
        .ok()?;
    let (tag, outer, rest) = tlv(&der)?;
    if tag != 0x30 || !rest.is_empty() {
        return None;
    }
    let (first, _, _) = tlv(outer)?;
    match first {
        // PKCS#1: SEQUENCE { INTEGER n, INTEGER e }
        0x02 => Some(der),
        // SPKI: SEQUENCE { SEQUENCE { OID rsaEncryption, NULL }, BIT STRING }
        0x30 => {
            let (_, alg, after_alg) = tlv(outer)?;
            let (oid_tag, oid, _) = tlv(alg)?;
            if oid_tag != 0x06 || oid != OID_RSA {
                return None;
            }
            let (bs_tag, bits, tail) = tlv(after_alg)?;
            if bs_tag != 0x03 || !tail.is_empty() || bits.first() != Some(&0) {
                return None;
            }
            Some(bits[1..].to_vec())
        }
        _ => None,
    }
}

/// Verify an official Kick RSA PKCS#1 v1.5 / SHA-256 webhook signature over
/// `"{message_id}.{timestamp}.{raw_body}"` using `public_key_pem`.
///
/// Fails closed (`false`) on empty/malformed PEM, missing/empty headers,
/// stale timestamp (when `now_and_window` is `Some((now, window))`), or
/// signature mismatch.
#[must_use]
pub fn verify_rsa_signature(
    public_key_pem: &str,
    headers: &HashMap<String, String>,
    body: &[u8],
    now_and_window: Option<(OffsetDateTime, Duration)>,
) -> bool {
    let Some(key_der) = public_key_pkcs1(public_key_pem) else {
        return false;
    };
    let Some(message_id) = get_header(headers, HEADER_MESSAGE_ID).filter(|s| !s.is_empty()) else {
        return false;
    };
    let Some(timestamp) = get_header(headers, HEADER_TIMESTAMP).filter(|s| !s.is_empty()) else {
        return false;
    };
    let Some(sig_b64) = get_header(headers, HEADER_SIGNATURE).filter(|s| !s.is_empty()) else {
        return false;
    };
    if let Some((now, window)) = now_and_window {
        let Ok(parsed_ts) = OffsetDateTime::parse(timestamp, &Rfc3339) else {
            return false;
        };
        let diff_secs = (now - parsed_ts).whole_seconds().unsigned_abs();
        if diff_secs > window.as_secs() {
            return false;
        }
    }
    let Ok(signature) = base64::engine::general_purpose::STANDARD.decode(sig_b64) else {
        return false;
    };

    let mut signed = Vec::with_capacity(message_id.len() + timestamp.len() + body.len() + 2);
    signed.extend_from_slice(message_id.as_bytes());
    signed.push(b'.');
    signed.extend_from_slice(timestamp.as_bytes());
    signed.push(b'.');
    signed.extend_from_slice(body);

    aws_lc_rs::signature::UnparsedPublicKey::new(
        &aws_lc_rs::signature::RSA_PKCS1_2048_8192_SHA256,
        &key_der,
    )
    .verify(&signed, &signature)
    .is_ok()
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use std::io::Write as _;
    use std::process::{Command, Stdio};
    use std::sync::atomic::{AtomicU64, Ordering};

    fn run_openssl(args: &[&str], stdin: &[u8]) -> Vec<u8> {
        let mut child = Command::new("openssl")
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .expect("openssl installed");
        child.stdin.take().unwrap().write_all(stdin).unwrap();
        let out = child.wait_with_output().unwrap();
        assert!(out.status.success(), "openssl {args:?} failed");
        out.stdout
    }

    fn ephemeral_rsa_keypair() -> (String, String) {
        let priv_pem = run_openssl(
            &[
                "genpkey",
                "-algorithm",
                "RSA",
                "-pkeyopt",
                "rsa_keygen_bits:2048",
            ],
            b"",
        );
        let pub_pem = run_openssl(&["pkey", "-pubout"], &priv_pem);
        (
            String::from_utf8(priv_pem).unwrap(),
            String::from_utf8(pub_pem).unwrap(),
        )
    }

    fn rsa_sign(priv_pem: &str, data: &[u8]) -> String {
        static COUNTER: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "kick-test-rsa-{}-{}.pem",
            std::process::id(),
            COUNTER.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::write(&path, priv_pem).unwrap();
        let sig = run_openssl(&["dgst", "-sha256", "-sign", path.to_str().unwrap()], data);
        let _ = std::fs::remove_file(&path);
        base64::engine::general_purpose::STANDARD.encode(sig)
    }

    #[test]
    fn hmac_verify_valid_tampered_case_insensitive_and_empty_secret() {
        let secret = "kick-webhook-secret";
        let body = br#"{"event":"chat.message.sent"}"#;
        let mut mac = HmacSha256::new_from_slice(secret.as_bytes()).unwrap();
        mac.update(body);
        let hex_sig = hex::encode(mac.finalize().into_bytes());

        assert!(verify_hmac_signature(secret.as_bytes(), body, &hex_sig));
        assert!(verify_hmac_signature(
            secret.as_bytes(),
            body,
            &format!("sha256={hex_sig}")
        ));
        assert!(!verify_hmac_signature(secret.as_bytes(), b"{}", &hex_sig));
        assert!(!verify_hmac_signature(b"", body, &hex_sig));
        assert!(!verify_hmac_signature(secret.as_bytes(), body, ""));
        assert!(!verify_hmac_signature(secret.as_bytes(), body, "short"));

        let headers =
            HashMap::from([("x-kick-signature".to_string(), format!("sha256={hex_sig}"))]);
        assert!(verify_signature(secret, &headers, body));
        assert!(!verify_signature("", &headers, body));
        assert!(!verify_signature(secret, &HashMap::new(), body));
    }

    #[test]
    fn rsa_verify_valid_tampered_stale_and_bad_keys() {
        let (priv_pem, pub_pem) = ephemeral_rsa_keypair();
        let msg_id = "01KBHE78QE4HZY1617DK5FC7YD";
        let ts = "2026-10-26T06:13:20Z";
        let now = OffsetDateTime::parse(ts, &Rfc3339).unwrap();
        let body = br#"{"broadcaster":{"user_id":1},"content":"hello"}"#;
        let signed = format!("{msg_id}.{ts}.{}", std::str::from_utf8(body).unwrap());
        let sig_b64 = rsa_sign(&priv_pem, signed.as_bytes());

        let headers = HashMap::from([
            ("kick-event-message-id".to_string(), msg_id.to_string()),
            ("kick-event-message-timestamp".to_string(), ts.to_string()),
            ("kick-event-signature".to_string(), sig_b64),
        ]);

        assert!(verify_rsa_signature(
            &pub_pem,
            &headers,
            body,
            Some((now, DEFAULT_REPLAY_WINDOW))
        ));
        // Tampered body fails closed.
        assert!(!verify_rsa_signature(
            &pub_pem,
            &headers,
            b"{}",
            Some((now, DEFAULT_REPLAY_WINDOW))
        ));
        // Stale timestamp fails closed.
        let stale_now = now + time::Duration::seconds(301);
        assert!(!verify_rsa_signature(
            &pub_pem,
            &headers,
            body,
            Some((stale_now, DEFAULT_REPLAY_WINDOW))
        ));
        // Empty or garbage PEM fails closed.
        for bad_key in [
            "",
            "   ",
            "not-a-key",
            "-----BEGIN PUBLIC KEY-----\n!!\n-----END PUBLIC KEY-----",
        ] {
            assert!(!verify_rsa_signature(bad_key, &headers, body, None));
        }
    }
}
