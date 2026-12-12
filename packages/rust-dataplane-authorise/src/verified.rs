//! The "already verified" seam. The table logic only accepts `Verified<T>`, and
//! the only way to build one is an explicit constructor naming who verified it.
//! No `From`, `Default` or deserialiser exists, so unverified input cannot reach
//! the table. In the real shared crate these constructors would be crate-private
//! to the verifier; here they are public so tests and callers can stand in for it.

use crate::ids::Kid;

/// The key class that signed an object (annex 2).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyClass {
    /// Offline root custodians.
    Root,
    /// The signer's `state` key.
    State,
    /// The `approval` service key.
    Approval,
    /// The `sts` production key.
    Sts,
    /// The pre-alpha and alpha only `machine+jwt` key (D61).
    Fallback,
    /// The key service's `cert` class (broker leaves).
    Cert,
    /// The release pipeline key.
    ReleaseEnablement,
    /// A bundle publisher key.
    Publisher,
}

/// Who verified a value and under which key. Built only by the named constructors.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Proof {
    by: VerifiedBy,
}

/// The verifier that vouches for a value.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VerifiedBy {
    /// A JWS or `Signed` envelope checked by the shared chain verifier.
    Chain {
        /// Class of the key the chain ended at.
        class: KeyClass,
        /// Key id that signed the object.
        kid: Kid,
    },
    /// `peer_identity` accepted an mTLS SVID or a pre-alpha/alpha `machine+jwt`.
    PeerIdentity,
    /// The authenticated in-pod Unix socket (D2).
    InPodSocket,
    /// A signed `state-row` read from verified state.
    StateRow,
    /// A MAC checked by the key service itself (e.g. `first_seen_at`).
    KeyServiceMac,
}

impl Proof {
    /// Records that the shared chain verifier checked a signature by `kid` of `class`.
    /// Use it only after the shared chain verifier accepted the signature.
    pub fn chain_verified(class: KeyClass, kid: Kid) -> Self {
        Self {
            by: VerifiedBy::Chain { class, kid },
        }
    }

    /// Records that `peer_identity` authenticated the peer.
    /// Use it only after `peer_identity` accepted an SVID or machine token.
    pub fn peer_identity() -> Self {
        Self {
            by: VerifiedBy::PeerIdentity,
        }
    }

    /// Records that the authenticated in-pod socket delivered the value.
    /// Use it only for values delivered over the authenticated Unix socket (D2).
    pub fn in_pod_socket() -> Self {
        Self {
            by: VerifiedBy::InPodSocket,
        }
    }

    /// Records that the value is a signed row of verified state.
    /// Use it only for values read from verified signed state.
    pub fn state_row() -> Self {
        Self {
            by: VerifiedBy::StateRow,
        }
    }

    /// Records that the key service verified its own MAC over the value.
    /// Use it only after the key service checked its own MAC.
    pub fn key_service_mac() -> Self {
        Self {
            by: VerifiedBy::KeyServiceMac,
        }
    }

    /// Returns who verified the value.
    /// Callers should match on it rather than assume a verifier.
    pub fn by(&self) -> &VerifiedBy {
        &self.by
    }

    /// Returns the signing key class when the proof is a chain verification.
    /// Returns `None` for non-chain proofs so a class check fails closed.
    pub fn chain_class(&self) -> Option<KeyClass> {
        match &self.by {
            VerifiedBy::Chain { class, .. } => Some(*class),
            _ => None,
        }
    }
}

/// A value whose authenticity was established before it reached the table. The
/// field is private, so the only construction path is [`Verified::assert_verified`].
///
/// ```compile_fail
/// use rust_dataplane_authorise::verified::{Proof, Verified};
/// // Struct-literal construction skips the verifier and must not compile.
/// let _forged = Verified { inner: 1u8, proof: Proof::state_row() };
/// ```
///
/// ```compile_fail
/// use rust_dataplane_authorise::verified::Verified;
/// // There is no `From` or `Default`: a bare value cannot become `Verified`.
/// let _forged: Verified<u8> = 1u8.into();
/// ```
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Verified<T> {
    inner: T,
    proof: Proof,
}

impl<T> Verified<T> {
    /// Wraps `inner` with the proof that a verifier accepted it. This is the one
    /// explicit constructor: callers state who verified the value.
    pub fn assert_verified(inner: T, proof: Proof) -> Self {
        Self { inner, proof }
    }

    /// Borrows the verified value.
    /// Read-only access; there is no way to take the value out unverified.
    pub fn get(&self) -> &T {
        &self.inner
    }

    /// Borrows the proof that names the verifier.
    /// Lets the table check who verified the value where the annex requires a specific verifier.
    pub fn proof(&self) -> &Proof {
        &self.proof
    }
}
