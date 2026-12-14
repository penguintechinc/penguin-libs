//! `binding.mac` computation and verification (spec §5.11, D30) — the
//! tenant-binding HMAC every [`StageEnvelope`] carries. `envelope.rs`'s doc
//! comments reference this module as "Task 19"; this is that landing, and
//! the single source of truth `svc-ingest` (minting) and `svc-process`/
//! `svc-action` (verification) should all call into instead of each
//! hand-rolling the formula.
//!
//! Reproduced byte-for-byte from `waddles core/svc_action/src/hop.rs`
//! (verified-correct, reviewed) — same formula, same keyring shape, same
//! constant-time comparison. That module's own doc comment already frames
//! swapping to this crate's `compute_binding_mac`/`verify_binding` as "a
//! drop-in replacement, not a behavior change"; this module is written to
//! honor that exactly. Refactoring `svc_action::hop` onto this helper is a
//! separate follow-up (requires a `penguin-spine` re-release and an
//! `svc_action` pin bump), not done here.
//!
//! **Known follow-up, not addressed here:** the wire formula concatenates
//! `tenant ‖ community ‖ workstream_id ‖ event_id ‖ trace_id` with no
//! delimiter or length prefix (spec §5.11 as published), which is a latent
//! canonicalization ambiguity — e.g. a boundary shift between adjacent
//! fields could in principle produce the same byte string from two
//! different tuples. A reviewer suggested domain separation (delimiters or
//! length-prefixing each field) to close this. That is a **spec change**
//! (§5.11 formula, §11.1 threat-model update) requiring a coordinated
//! `svc-ingest`/`svc-process`/`svc-action` rollout — every already-minted
//! envelope's MAC would stop verifying otherwise — so it is not done
//! unilaterally in this module. Tracked as a follow-up.

use hmac::{Hmac, Mac};
use sha2::Sha256;
use subtle::ConstantTimeEq;
use zeroize::{Zeroize, ZeroizeOnDrop};

use crate::envelope::{
    ENVELOPE_SCHEMA_VERSION, LEGACY_ENVELOPE_SCHEMA_VERSION, StageEnvelope,
    trace_id_from_traceparent,
};
use crate::scope::TENANT_WIDE_SEGMENT;

type HmacSha256 = Hmac<Sha256>;

/// Minimum accepted HMAC-SHA256 key length in bytes (256 bits) for
/// `ENVELOPE_BINDING_KEYS`.
pub const MIN_BINDING_KEY_LEN: usize = 32;

/// Errors from keyring construction, MAC computation, or MAC verification —
/// every fallible operation this module exposes returns one of these.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum BindingError {
    /// `binding.mac` did not recompute to the value on the wire under the
    /// claimed `kid`.
    #[error("binding.mac mismatch")]
    MacMismatch,
    /// The claimed `kid` names a key this [`KeyRing`] does not hold.
    #[error("binding.kid {0:?} is not a known key version")]
    UnknownKid(String),
    /// An `ENVELOPE_BINDING_KEYS` entry was not of the form `kid:hexkey`.
    /// Never embeds the raw entry text because it may contain secret key
    /// material.
    #[error("ENVELOPE_BINDING_KEYS entry is malformed (expected kid:hexkey)")]
    MalformedKeyEntry,
    /// An `ENVELOPE_BINDING_KEYS` entry's key material was not valid hex.
    #[error("ENVELOPE_BINDING_KEYS entry for kid {0:?} is not valid hex: {1}")]
    InvalidKeyHex(String, String),
    /// An `ENVELOPE_BINDING_KEYS` entry's decoded key material was shorter
    /// than [`MIN_BINDING_KEY_LEN`] bytes.
    #[error(
        "ENVELOPE_BINDING_KEYS entry for kid {kid:?} is too short ({len} bytes; minimum is {min} bytes)"
    )]
    KeyTooShort {
        /// The key identifier whose key material was too short.
        kid: String,
        /// Actual decoded key length in bytes.
        len: usize,
        /// Minimum required key length in bytes.
        min: usize,
    },
    /// Two entries in `ENVELOPE_BINDING_KEYS` shared the same `kid`.
    #[error("ENVELOPE_BINDING_KEYS contains duplicate kid {0:?}")]
    DuplicateKid(String),
    /// [`KeyRing::parse`] produced zero entries — a misconfigured or
    /// missing keyring must be a hard startup error, never a silent
    /// "every MAC fails" (which would DLQ 100% of traffic) or "every MAC
    /// passes" (which would defeat the tenant wall entirely).
    #[error("keyring is empty -- binding-MAC verification cannot start with no keys")]
    EmptyKeyring,
}

/// Symmetric HMAC key material for `binding.mac`, keyed by `kid` (spec
/// §5.11: "Keys are named by `kid` and rotated with an overlap window").
/// Verification accepts a MAC produced under any `kid` the ring holds; this
/// type only looks keys up, it never decides which `kid` is "current" —
/// that policy lives with the caller (`svc-ingest`'s minting config).
///
/// `Debug` is hand-written and redacted (prints only key count and `kid`s,
/// never raw key bytes), and key material is zeroized on drop.
#[derive(Clone)]
pub struct KeyRing {
    keys: Vec<(String, Vec<u8>)>,
}

impl std::fmt::Debug for KeyRing {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let kids: Vec<&str> = self.keys.iter().map(|(k, _)| k.as_str()).collect();
        f.debug_struct("KeyRing")
            .field("key_count", &self.keys.len())
            .field("kids", &kids)
            .finish()
    }
}

impl Drop for KeyRing {
    fn drop(&mut self) {
        for (_, key) in &mut self.keys {
            key.zeroize();
        }
    }
}

impl ZeroizeOnDrop for KeyRing {}

impl KeyRing {
    /// Builds a ring directly from `(kid, key_bytes)` pairs — the
    /// programmatic constructor tests and callers with their own key
    /// sourcing use. Does not reject an empty `Vec`; callers that must
    /// enforce the "non-empty at startup" rule should use
    /// [`KeyRing::parse`] instead.
    pub fn new(keys: Vec<(String, Vec<u8>)>) -> Self {
        Self { keys }
    }

    /// Parses the `ENVELOPE_BINDING_KEYS` env-var shape:
    /// `kid1:hexkey1,kid2:hexkey2`. Refuses to build an empty ring (spec
    /// §5.11, §12.3), rejects keys shorter than [`MIN_BINDING_KEY_LEN`]
    /// bytes, and rejects duplicate `kid`s.
    pub fn parse(raw: &str) -> Result<Self, BindingError> {
        let mut keys: Vec<(String, Vec<u8>)> = Vec::new();
        for entry in raw.split(',') {
            let entry = entry.trim();
            if entry.is_empty() {
                continue;
            }
            let (kid, hexkey) = entry
                .split_once(':')
                .ok_or(BindingError::MalformedKeyEntry)?;
            if kid.is_empty() || hexkey.is_empty() {
                return Err(BindingError::MalformedKeyEntry);
            }
            if keys.iter().any(|(k, _)| k == kid) {
                return Err(BindingError::DuplicateKid(kid.to_string()));
            }
            let key_bytes = hex::decode(hexkey)
                .map_err(|e| BindingError::InvalidKeyHex(kid.to_string(), e.to_string()))?;
            if key_bytes.len() < MIN_BINDING_KEY_LEN {
                return Err(BindingError::KeyTooShort {
                    kid: kid.to_string(),
                    len: key_bytes.len(),
                    min: MIN_BINDING_KEY_LEN,
                });
            }
            keys.push((kid.to_string(), key_bytes));
        }
        if keys.is_empty() {
            return Err(BindingError::EmptyKeyring);
        }
        Ok(Self { keys })
    }

    /// Looks up the key bytes for a `kid`, or `None` if this ring doesn't
    /// hold it.
    fn key_for(&self, kid: &str) -> Option<&[u8]> {
        self.keys
            .iter()
            .find(|(k, _)| k == kid)
            .map(|(_, v)| v.as_slice())
    }
}

/// Computes `binding.mac` (spec §5.11's exact formula):
/// `hex(HMAC-SHA256(k_binding[kid], tenant ‖ community ‖ workstream_id ‖
/// event_id ‖ trace_id))`, where `community` renders as
/// [`TENANT_WIDE_SEGMENT`] when absent and `trace_id` is the 32-hex
/// trace-id segment of `traceparent` (empty string when no trace is
/// present). Exposed directly for `svc-ingest`'s minting path and for
/// tests; verification should go through [`verify_binding`] instead so the
/// constant-time comparison can't be forgotten at a call site.
pub fn compute_binding_mac(
    ring: &KeyRing,
    kid: &str,
    tenant: &str,
    community: Option<&str>,
    workstream_id: &str,
    event_id: &str,
    trace_id: Option<&str>,
) -> Result<String, BindingError> {
    let key = ring
        .key_for(kid)
        .ok_or_else(|| BindingError::UnknownKid(kid.to_string()))?;
    // HMAC accepts key material of any length (RFC 2104) -- this only
    // fails for a `Mac` implementation with a fixed key-size requirement,
    // which `Hmac<Sha256>` is not, so this branch is not reachable in
    // practice. Mapped to `MacMismatch` rather than `.expect()`-ed away, in
    // keeping with "no unwrap/expect outside tests" even for a practically
    // infallible call.
    let mut mac = HmacSha256::new_from_slice(key).map_err(|_| BindingError::MacMismatch)?;
    mac.update(tenant.as_bytes());
    mac.update(community.unwrap_or(TENANT_WIDE_SEGMENT).as_bytes());
    mac.update(workstream_id.as_bytes());
    mac.update(event_id.as_bytes());
    mac.update(trace_id.unwrap_or("").as_bytes());
    Ok(hex::encode(mac.finalize().into_bytes()))
}

/// Domain-separation tag prefixed to every v3 MAC input so a v3 MAC can
/// never be confused with (or replayed as) a v2 one.
const BINDING_V3_DOMAIN: &[u8] = b"waddles.binding.v3\0";

/// Feeds one string into a v3 MAC input as `u32-BE length || bytes`, closing
/// the field-boundary ambiguity the unframed v2 formula has.
fn update_framed(mac: &mut HmacSha256, field: &[u8]) {
    // Field lengths are bounded far below u32::MAX by envelope validation
    // and the stream-entry size; saturate rather than panic regardless.
    let len = u32::try_from(field.len()).unwrap_or(u32::MAX);
    mac.update(&len.to_be_bytes());
    mac.update(field);
}

/// Computes the **schema-v3** `binding.mac`: the AUTHORITATIVE numeric
/// scope keys `tenant_id`/`community_id` are part of the signed input,
/// so swapping either on an otherwise-valid message (cross-tenant
/// injection) invalidates the MAC. The display strings are bound too (for
/// integrity), and -- unlike the v2 formula -- every field is
/// length-prefixed and the input is domain-tagged, so there is no
/// concatenation ambiguity and a v2 MAC can never verify as v3 (or vice
/// versa). Input: `domain || tenant_id:i64-BE || community_id:i32-BE ||
/// frame(tenant) || presence(community)+frame(community) ||
/// frame(workstream_id) || frame(event_id) || frame(trace_id or "")`.
#[allow(clippy::too_many_arguments)]
pub fn compute_binding_mac_v3(
    ring: &KeyRing,
    kid: &str,
    tenant_id: i64,
    community_id: i32,
    tenant: &str,
    community: Option<&str>,
    workstream_id: &str,
    event_id: &str,
    trace_id: Option<&str>,
) -> Result<String, BindingError> {
    let key = ring
        .key_for(kid)
        .ok_or_else(|| BindingError::UnknownKid(kid.to_string()))?;
    let mut mac = HmacSha256::new_from_slice(key).map_err(|_| BindingError::MacMismatch)?;
    mac.update(BINDING_V3_DOMAIN);
    mac.update(&tenant_id.to_be_bytes());
    mac.update(&community_id.to_be_bytes());
    update_framed(&mut mac, tenant.as_bytes());
    match community {
        Some(c) => {
            mac.update(&[1u8]);
            update_framed(&mut mac, c.as_bytes());
        }
        None => mac.update(&[0u8]),
    }
    update_framed(&mut mac, workstream_id.as_bytes());
    update_framed(&mut mac, event_id.as_bytes());
    update_framed(&mut mac, trace_id.unwrap_or("").as_bytes());
    Ok(hex::encode(mac.finalize().into_bytes()))
}

/// Recomputes `env.binding.mac` under `env.binding.kid` and compares
/// against the value on the wire in constant time (`subtle`) — a
/// variable-time `==` on a MAC is a timing side channel a network attacker
/// can use to forge a valid one byte at a time. Implements spec §5.11
/// verification check 1 only ("`binding.mac` recomputes to the value on the
/// envelope, under the `kid` it names"); checks 2-4 (tenant/community vs.
/// the stream key, grant/install-approval scope, credential/target
/// resolution) are the calling stage's own responsibility — see the module
/// doc for why they aren't part of this shared primitive.
pub fn verify_binding(ring: &KeyRing, env: &StageEnvelope) -> Result<(), BindingError> {
    let trace_id = env
        .trace
        .as_ref()
        .and_then(|t| trace_id_from_traceparent(&t.traceparent));
    // Dispatch on the envelope's own schema_version. The version is NOT
    // itself covered by the MAC, but it does not need to be: the two
    // formulas are domain-separated, so flipping `schema_version` on a wire
    // envelope selects the wrong formula and the MAC fails -- there is no
    // downgrade path from v3 to the numeric-id-less v2 formula.
    let expected = match env.schema_version {
        ENVELOPE_SCHEMA_VERSION => {
            // A v3 envelope always carries both ids (enforced at parse); a
            // hand-built one missing them is a hard failure, never "skip".
            let (Some(tenant_id), Some(community_id)) = (env.tenant_id, env.community_id) else {
                return Err(BindingError::MacMismatch);
            };
            compute_binding_mac_v3(
                ring,
                &env.binding.kid,
                tenant_id,
                community_id,
                &env.tenant,
                env.community.as_deref(),
                &env.workstream_id,
                &env.event_id,
                trace_id,
            )?
        }
        LEGACY_ENVELOPE_SCHEMA_VERSION => {
            // A v2 MAC does not cover the numeric ids, so a v2 envelope
            // smuggling them in is rejected rather than trusted.
            if env.tenant_id.is_some() || env.community_id.is_some() {
                return Err(BindingError::MacMismatch);
            }
            compute_binding_mac(
                ring,
                &env.binding.kid,
                &env.tenant,
                env.community.as_deref(),
                &env.workstream_id,
                &env.event_id,
                trace_id,
            )?
        }
        _ => return Err(BindingError::MacMismatch),
    };
    let expected_bytes = expected.as_bytes();
    let actual_bytes = env.binding.mac.as_bytes();
    if expected_bytes.len() == actual_bytes.len() && bool::from(expected_bytes.ct_eq(actual_bytes))
    {
        Ok(())
    } else {
        Err(BindingError::MacMismatch)
    }
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used)]
    use super::*;

    // Canonical test vectors — same tenant/community/workstream_id/
    // event_id/traceparent tuple `waddles core/svc_action/src/hop.rs`'s own
    // test fixtures use (`ring()`/`valid_envelope`/`mac_for` there), so both
    // repos exercise byte-identical inputs. The literal hex outputs below
    // were captured from this crate's own `compute_binding_mac` (not
    // hand-computed), giving a pinned regression value in addition to the
    // determinism checks further down.
    const TENANT: &str = "acme";
    const COMMUNITY: &str = "main";
    const WORKSTREAM_ID: &str = "8f14e45f-ceea-467e-adde-3fb5c9752730";
    const EVENT_ID: &str = "3fa85f64-5717-4562-b3fc-2c963f66afa6";
    const TRACEPARENT: &str = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";
    const TRACE_ID: &str = "4bf92f3577b34da6a3ce929d0e0e4736";

    const V3_PINNED_MAC: &str = "4a7246ec724fb1cdcd88bc37b7243ecd3a10a4eec39d01a8cd3cd24f06db5fc2";
    const K1_MAIN_MAC: &str = "d94c3849257550fe817c399410113a45e22b1c9203fbd02908f6bcc19df95f3f";
    const K2_MAIN_MAC: &str = "543a96e6e39083ca2405e603ecd28f33ce38866d437b52349836d9251046a279";
    const K1_TENANT_WIDE_MAC: &str =
        "dbd314bbfd446050f1caeb02f0af18e79059ff6daae4fc4c548532e34f4ed6a9";
    const K1_NO_TRACE_MAC: &str =
        "3e856f8b2ee9566e36f448ed0a0c2406499ca003e54fc5f2aad0ea237efb1115";
    const K1_OTHER_TENANT_MAC: &str =
        "a9b5486de948f27f1874e612675024ffffa6bae0b0d7054189517409e9419fab";

    fn ring() -> KeyRing {
        KeyRing::new(vec![
            ("k1".to_string(), vec![1u8; 32]),
            ("k2".to_string(), vec![2u8; 32]),
        ])
    }

    fn valid_envelope(mac: String, kid: &str) -> StageEnvelope {
        serde_json::from_value(serde_json::json!({
            "schema_version": 2,
            "tenant": TENANT,
            "community": COMMUNITY,
            "app_id": "penguintechinc.waddles.commands",
            "stage": "action",
            "event": {
                "platform": "twitch",
                "event_type": "chat.message",
                "actor": "some_user",
                "payload": {},
                "occurred_at": "2026-09-14T12:00:00.000Z",
                "source": null
            },
            "ts": "2026-09-14T12:00:00.123Z",
            "target_app_id": null,
            "workstream_id": WORKSTREAM_ID,
            "event_id": EVENT_ID,
            "session_id": null,
            "trace": {
                "traceparent": TRACEPARENT,
                "tracestate": null
            },
            "binding": {"kid": kid, "mac": mac}
        }))
        .unwrap()
    }

    fn mac_for(ring: &KeyRing, kid: &str) -> String {
        compute_binding_mac(
            ring,
            kid,
            TENANT,
            Some(COMMUNITY),
            WORKSTREAM_ID,
            EVENT_ID,
            Some(TRACE_ID),
        )
        .unwrap()
    }

    #[test]
    fn compute_binding_mac_matches_the_canonical_k1_vector() {
        assert_eq!(mac_for(&ring(), "k1"), K1_MAIN_MAC);
    }

    #[test]
    fn compute_binding_mac_matches_the_canonical_k2_vector() {
        assert_eq!(mac_for(&ring(), "k2"), K2_MAIN_MAC);
    }

    #[test]
    fn compute_binding_mac_matches_the_canonical_tenant_wide_vector() {
        let mac = compute_binding_mac(
            &ring(),
            "k1",
            TENANT,
            None,
            WORKSTREAM_ID,
            EVENT_ID,
            Some(TRACE_ID),
        )
        .unwrap();
        assert_eq!(mac, K1_TENANT_WIDE_MAC);
    }

    #[test]
    fn compute_binding_mac_matches_the_canonical_no_trace_vector() {
        let mac = compute_binding_mac(
            &ring(),
            "k1",
            TENANT,
            Some(COMMUNITY),
            WORKSTREAM_ID,
            EVENT_ID,
            None,
        )
        .unwrap();
        assert_eq!(mac, K1_NO_TRACE_MAC);
    }

    #[test]
    fn compute_mac_is_deterministic_and_64_hex_chars() {
        let mac1 = mac_for(&ring(), "k1");
        let mac2 = mac_for(&ring(), "k1");
        assert_eq!(mac1, mac2);
        assert_eq!(mac1.len(), 64);
        assert!(mac1.chars().all(|c| c.is_ascii_hexdigit()));
    }

    #[test]
    fn different_kid_produces_a_different_mac() {
        assert_ne!(mac_for(&ring(), "k1"), mac_for(&ring(), "k2"));
    }

    #[test]
    fn compute_mac_rejects_unknown_kid() {
        let err = compute_binding_mac(&ring(), "nope", TENANT, None, "w", "e", None).unwrap_err();
        assert_eq!(err, BindingError::UnknownKid("nope".to_string()));
    }

    #[test]
    fn keyring_parse_reads_kid_hexkey_pairs() {
        let k1_hex = "01".repeat(32);
        let k2_hex = "ff".repeat(32);
        let raw = format!("k1:{k1_hex},k2:{k2_hex}");
        let ring = KeyRing::parse(&raw).unwrap();
        assert_eq!(ring.key_for("k1"), Some(&[0x01u8; 32][..]));
        assert_eq!(ring.key_for("k2"), Some(&[0xffu8; 32][..]));
    }

    #[test]
    fn keyring_parse_rejects_short_keys() {
        let err = KeyRing::parse("k2:ff").unwrap_err();
        assert_eq!(
            err,
            BindingError::KeyTooShort {
                kid: "k2".to_string(),
                len: 1,
                min: MIN_BINDING_KEY_LEN,
            }
        );
        let thirty_one = "aa".repeat(31);
        let err = KeyRing::parse(&format!("k1:{thirty_one}")).unwrap_err();
        assert_eq!(
            err,
            BindingError::KeyTooShort {
                kid: "k1".to_string(),
                len: 31,
                min: MIN_BINDING_KEY_LEN,
            }
        );
    }

    #[test]
    fn keyring_parse_rejects_duplicate_kids() {
        let k1_hex = "11".repeat(32);
        let k2_hex = "22".repeat(32);
        let err = KeyRing::parse(&format!("k1:{k1_hex},k1:{k2_hex}")).unwrap_err();
        assert_eq!(err, BindingError::DuplicateKid("k1".to_string()));
    }

    #[test]
    fn keyring_debug_is_redacted_and_never_leaks_key_bytes() {
        let ring = KeyRing::new(vec![
            ("k1".to_string(), vec![0xab; 32]),
            ("k2".to_string(), vec![0xcd; 32]),
        ]);
        let dbg = format!("{ring:?}");
        assert!(dbg.contains("key_count: 2"), "{dbg}");
        assert!(dbg.contains("k1"), "{dbg}");
        assert!(dbg.contains("k2"), "{dbg}");
        assert!(!dbg.contains("171"), "raw decimal byte leaked: {dbg}");
        assert!(!dbg.contains("205"), "raw decimal byte leaked: {dbg}");
        assert!(!dbg.contains("ab"), "raw hex byte leaked: {dbg}");
    }

    #[test]
    fn keyring_parse_rejects_empty_string() {
        assert_eq!(KeyRing::parse("").unwrap_err(), BindingError::EmptyKeyring);
    }

    #[test]
    fn keyring_parse_rejects_malformed_entry_without_leaking_secret() {
        let secret = "super-secret-entry-no-colon-deadbeef";
        let err = KeyRing::parse(secret).unwrap_err();
        assert_eq!(err, BindingError::MalformedKeyEntry);
        assert!(
            !err.to_string().contains(secret),
            "MalformedKeyEntry must never embed raw entry: {err}"
        );
        assert_eq!(
            KeyRing::parse("k1:").unwrap_err(),
            BindingError::MalformedKeyEntry
        );
        assert_eq!(
            KeyRing::parse(":deadbeef").unwrap_err(),
            BindingError::MalformedKeyEntry
        );
    }

    #[test]
    fn keyring_parse_rejects_invalid_hex() {
        assert!(matches!(
            KeyRing::parse("k1:zzzz"),
            Err(BindingError::InvalidKeyHex(_, _))
        ));
    }

    #[test]
    fn valid_mac_and_kid_verifies() {
        let ring = ring();
        let mac = mac_for(&ring, "k1");
        let env = valid_envelope(mac, "k1");
        assert!(verify_binding(&ring, &env).is_ok());
    }

    // -- tampered MAC: one hex character flipped, still 64 valid hex chars,
    // just wrong -- must be rejected regardless of which kid is claimed. --
    #[test]
    fn tampered_mac_is_rejected() {
        let ring = ring();
        let mut mac = mac_for(&ring, "k1");
        let flipped = if &mac[0..1] == "0" { "1" } else { "0" };
        mac.replace_range(0..1, flipped);
        let env = valid_envelope(mac, "k1");
        assert_eq!(
            verify_binding(&ring, &env).unwrap_err(),
            BindingError::MacMismatch
        );
    }

    #[test]
    fn unknown_kid_on_envelope_is_rejected() {
        let ring = ring();
        let mac = mac_for(&ring, "k1");
        let env = valid_envelope(mac, "k99");
        assert!(matches!(
            verify_binding(&ring, &env),
            Err(BindingError::UnknownKid(_))
        ));
    }

    // -- cross-tenant: a MAC minted for tenant "other-tenant" replayed onto
    // an envelope claiming tenant "acme" must not verify -- the tenant
    // string is part of the HMAC input, not sourced or checked separately,
    // so recomputation under the claimed (wrong) tenant simply disagrees. --
    #[test]
    fn cross_tenant_mac_reuse_is_rejected() {
        let ring = ring();
        let other_tenant_mac = compute_binding_mac(
            &ring,
            "k1",
            "other-tenant",
            Some(COMMUNITY),
            WORKSTREAM_ID,
            EVENT_ID,
            Some(TRACE_ID),
        )
        .unwrap();
        assert_eq!(other_tenant_mac, K1_OTHER_TENANT_MAC);
        // Same MAC, but stamped onto an envelope claiming tenant "acme".
        let env = valid_envelope(other_tenant_mac, "k1");
        assert_eq!(
            verify_binding(&ring, &env).unwrap_err(),
            BindingError::MacMismatch
        );
    }

    #[test]
    fn verify_binding_with_no_trace_present() {
        let ring = ring();
        let mac = compute_binding_mac(
            &ring,
            "k1",
            TENANT,
            Some(COMMUNITY),
            WORKSTREAM_ID,
            EVENT_ID,
            None,
        )
        .unwrap();
        let mut v = serde_json::json!({
            "schema_version": 2,
            "tenant": TENANT,
            "community": COMMUNITY,
            "app_id": "penguintechinc.waddles.commands",
            "stage": "action",
            "event": {
                "platform": "twitch",
                "event_type": "chat.message",
                "actor": "some_user",
                "payload": {},
                "occurred_at": "2026-09-14T12:00:00.000Z",
                "source": null
            },
            "ts": "2026-09-14T12:00:00.123Z",
            "target_app_id": null,
            "workstream_id": WORKSTREAM_ID,
            "event_id": EVENT_ID,
            "session_id": null,
            "trace": null,
            "binding": {"kid": "k1", "mac": mac}
        });
        v.as_object_mut().unwrap().remove("trace");
        let env: StageEnvelope = serde_json::from_value(v).unwrap();
        assert!(verify_binding(&ring, &env).is_ok());
    }

    #[test]
    fn boundary_check_error_messages_name_the_offending_value() {
        let err = BindingError::UnknownKid("k99".to_string());
        assert!(err.to_string().contains("k99"));
        let err = BindingError::MalformedKeyEntry;
        assert!(err.to_string().contains("malformed"));
        let err = BindingError::InvalidKeyHex("k1".to_string(), "odd length".to_string());
        assert!(err.to_string().contains("k1"));
        assert!(err.to_string().contains("odd length"));
        let err = BindingError::KeyTooShort {
            kid: "k1".to_string(),
            len: 16,
            min: 32,
        };
        assert!(err.to_string().contains("k1"));
        assert!(err.to_string().contains("16"));
        let err = BindingError::DuplicateKid("k1".to_string());
        assert!(err.to_string().contains("k1"));
    }

    // ---- schema v3 (numeric scope) -------------------------------------

    const TENANT_ID: i64 = 10;
    const COMMUNITY_ID: i32 = 7;

    fn v3_mac(ring: &KeyRing, tenant_id: i64, community_id: i32) -> String {
        compute_binding_mac_v3(
            ring,
            "k1",
            tenant_id,
            community_id,
            TENANT,
            Some(COMMUNITY),
            WORKSTREAM_ID,
            EVENT_ID,
            Some(TRACE_ID),
        )
        .unwrap()
    }

    fn v3_envelope_json(mac: &str) -> serde_json::Value {
        serde_json::json!({
            "schema_version": 3,
            "tenant": TENANT,
            "community": COMMUNITY,
            "tenant_id": TENANT_ID,
            "community_id": COMMUNITY_ID,
            "app_id": "penguintechinc.waddles.commands",
            "stage": "action",
            "event": {
                "platform": "twitch",
                "event_type": "chat.message",
                "actor": "some_user",
                "payload": {},
                "occurred_at": "2026-09-14T12:00:00.000Z",
                "source": null
            },
            "ts": "2026-09-14T12:00:00.123Z",
            "target_app_id": null,
            "workstream_id": WORKSTREAM_ID,
            "event_id": EVENT_ID,
            "session_id": null,
            "trace": {"traceparent": TRACEPARENT, "tracestate": null},
            "binding": {"kid": "k1", "mac": mac}
        })
    }

    fn v3_envelope(mac: &str) -> StageEnvelope {
        serde_json::from_value(v3_envelope_json(mac)).unwrap()
    }

    #[test]
    fn v3_mac_verifies_and_is_deterministic() {
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        assert_eq!(mac, v3_mac(&ring, TENANT_ID, COMMUNITY_ID));
        assert!(verify_binding(&ring, &v3_envelope(&mac)).is_ok());
    }

    // regression: numeric-scope -- the whole point of binding the ids is that
    // swapping tenant_id 10 -> 20 on a validly-signed message (cross-tenant
    // injection) must NOT verify.
    #[test]
    fn mutating_tenant_id_invalidates_the_mac() {
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        let mut env = v3_envelope(&mac);
        env.tenant_id = Some(20);
        assert_eq!(
            verify_binding(&ring, &env).unwrap_err(),
            BindingError::MacMismatch
        );
    }

    #[test]
    fn mutating_community_id_invalidates_the_mac() {
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        for swapped in [0, 8, i32::MAX] {
            let mut env = v3_envelope(&mac);
            env.community_id = Some(swapped);
            assert_eq!(
                verify_binding(&ring, &env).unwrap_err(),
                BindingError::MacMismatch,
                "community_id {swapped}"
            );
        }
    }

    #[test]
    fn mutating_any_bound_string_invalidates_the_v3_mac() {
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        let mut env = v3_envelope(&mac);
        env.tenant = "other".to_string();
        assert!(verify_binding(&ring, &env).is_err());
        let mut env = v3_envelope(&mac);
        env.community = None;
        assert!(verify_binding(&ring, &env).is_err());
        let mut env = v3_envelope(&mac);
        env.workstream_id = "00000000-0000-4000-8000-000000000000".to_string();
        assert!(verify_binding(&ring, &env).is_err());
    }

    #[test]
    fn dropping_a_numeric_id_on_a_hand_built_v3_envelope_fails_verification() {
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        let mut env = v3_envelope(&mac);
        env.tenant_id = None;
        assert!(verify_binding(&ring, &env).is_err());
        let mut env = v3_envelope(&mac);
        env.community_id = None;
        assert!(verify_binding(&ring, &env).is_err());
    }

    #[test]
    fn v2_and_v3_macs_never_cross_verify() {
        let ring = ring();
        // v3 MAC presented as a v2 envelope (downgrade): ids stripped.
        let v3 = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        let mut downgraded = v3_envelope(&v3);
        downgraded.schema_version = 2;
        downgraded.tenant_id = None;
        downgraded.community_id = None;
        assert!(verify_binding(&ring, &downgraded).is_err());
        // v2 MAC presented as a v3 envelope (upgrade): ids attached.
        let v2 = mac_for(&ring, "k1");
        assert!(verify_binding(&ring, &v3_envelope(&v2)).is_err());
    }

    #[test]
    fn a_v2_envelope_smuggling_numeric_ids_is_rejected_by_verify() {
        let ring = ring();
        let mut env = valid_envelope(mac_for(&ring, "k1"), "k1");
        assert!(verify_binding(&ring, &env).is_ok());
        env.tenant_id = Some(TENANT_ID);
        assert_eq!(
            verify_binding(&ring, &env).unwrap_err(),
            BindingError::MacMismatch
        );
    }

    #[test]
    fn unknown_schema_version_never_verifies() {
        let ring = ring();
        let mut env = valid_envelope(mac_for(&ring, "k1"), "k1");
        env.schema_version = 99;
        assert!(verify_binding(&ring, &env).is_err());
    }

    #[test]
    fn v3_mac_has_no_field_boundary_ambiguity() {
        let ring = ring();
        let mac = |tenant: &str, community: &str| {
            compute_binding_mac_v3(
                &ring,
                "k1",
                1,
                1,
                tenant,
                Some(community),
                WORKSTREAM_ID,
                EVENT_ID,
                None,
            )
            .unwrap()
        };
        // The unframed v2 formula collides these; v3 must not.
        assert_ne!(mac("ab", "c"), mac("a", "bc"));
        // A community literally named "_tenant" is not the tenant-wide marker.
        let wide =
            compute_binding_mac_v3(&ring, "k1", 1, 0, "t", None, WORKSTREAM_ID, EVENT_ID, None)
                .unwrap();
        let named = compute_binding_mac_v3(
            &ring,
            "k1",
            1,
            0,
            "t",
            Some("_tenant"),
            WORKSTREAM_ID,
            EVENT_ID,
            None,
        )
        .unwrap();
        assert_ne!(wide, named);
    }

    #[test]
    fn v3_mac_pinned_vector() {
        // Pinned regression value: any accidental change to the canonical
        // v3 input encoding (which would orphan every in-flight envelope)
        // fails here loudly.
        let ring = ring();
        let mac = v3_mac(&ring, TENANT_ID, COMMUNITY_ID);
        assert_eq!(mac, V3_PINNED_MAC);
    }

    #[test]
    fn v3_unknown_kid_is_reported() {
        let ring = ring();
        assert_eq!(
            compute_binding_mac_v3(&ring, "nope", 1, 1, "t", None, "w", "e", None).unwrap_err(),
            BindingError::UnknownKid("nope".to_string())
        );
    }
}
