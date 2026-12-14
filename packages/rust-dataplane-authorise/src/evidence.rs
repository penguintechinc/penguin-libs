//! Typed evidence and the request. Every evidence type is wrapped in
//! `Verified<_>`, so the table cannot be reached with unverified input. Hashing
//! is out of scope: digests are supplied already computed (AMBIGUITY-16).
//! Evidence enums hold values inline; boxing is a later optimisation, not a design point.

#![allow(clippy::large_enum_variant)]

use std::collections::BTreeSet;

use crate::ids::*;
use crate::state::{JobKind, OriginKind};
use crate::verified::{KeyClass, Verified};

/// What a broker leaf certificate may be used for (annex 2: only leaves carry purposes).
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Purpose {
    /// Sign `stream-entry`, call proofs, `event-entry` (gateway).
    Writer,
    /// Mint `event` origin tokens (`svc-gateway` only).
    EventMint,
}

/// A broker leaf `key-cert`, already chain-verified.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LeafCert {
    /// Key id.
    pub kid: Kid,
    /// Class the cert chains to.
    pub class: KeyClass,
    /// `ca` flag: true for a class key, false for a leaf.
    pub ca: bool,
    /// Purposes the leaf carries.
    pub purposes: BTreeSet<Purpose>,
    /// Pod type of the leaf (from its SVID).
    pub pod_type: PodType,
    /// Validity start.
    pub not_before: Secs,
    /// Validity end.
    pub not_after: Secs,
}

/// `origin+jwt` kind `user` (annex 4.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UserOrigin {
    /// Tenant claim.
    pub tenant: TenantId,
    /// Team claim.
    pub team: Option<TeamId>,
    /// App the user acted through.
    pub app: BundleId,
    /// Source claim.
    pub src: SrcId,
    /// Subject (a UUID).
    pub sub: SubjectId,
    /// Token `scopes[]`.
    pub scopes: BTreeSet<RequiredScope>,
    /// Token id.
    pub jti: Jti,
    /// Issued at.
    pub iat: Secs,
    /// Expiry.
    pub exp: Secs,
}

/// `origin+jwt` kind `event` (annex 4.1): no scopes and no target list.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventOrigin {
    /// Tenant claim.
    pub tenant: TenantId,
    /// Source claim.
    pub src: SrcId,
    /// The integration's team; `None` if tenant-wide.
    pub team: Option<TeamId>,
    /// Event id.
    pub event_id: String,
    /// Token id.
    pub jti: Jti,
    /// Issued at.
    pub iat: Secs,
    /// Expiry.
    pub exp: Secs,
    /// Minter leaf (stapled `origin_cert`, or fetched by `GetCert`), verified.
    pub minter: Verified<LeafCert>,
}

/// A timer origin: `(schedule, tick)` only; no token (annex 4.1).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TimerTick {
    /// Schedule id.
    pub schedule: ScheduleId,
    /// Tick time.
    pub tick: Secs,
}

/// The origin of a chain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Origin {
    /// A user token.
    User(Verified<UserOrigin>),
    /// An event token.
    Event(Verified<EventOrigin>),
    /// A timer tick from a signed window.
    Timer(Verified<TimerTick>),
}

impl Origin {
    /// The kind of this origin.
    /// Used to match the tool's `origin_kinds` and to decide EQ10 root class.
    pub fn kind(&self) -> OriginKind {
        match self {
            Origin::User(_) => OriginKind::User,
            Origin::Event(_) => OriginKind::Event,
            Origin::Timer(_) => OriginKind::Timer,
        }
    }
}

/// The caller named by a claim link or a header: bundle id plus digest.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CallerRef {
    /// Bundle id.
    pub id: BundleId,
    /// Bundle digest.
    pub digest: Digest,
}

/// Header fields shared by `event-entry` and `stream-entry`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EntryHeader {
    /// Writer leaf (stapled), verified.
    pub writer: Verified<LeafCert>,
    /// Server-attested `signed_at`.
    pub signed_at: Secs,
    /// Header tenant.
    pub tenant: TenantId,
    /// Header team.
    pub team: Option<TeamId>,
    /// `target_pod_type` named in the header.
    pub target_pod_type: PodType,
    /// `origin_digest` carried in the header.
    pub origin_digest: Digest,
    /// Digest of the origin bytes, computed by the caller (EQ8).
    pub origin_bytes_digest: Digest,
}

/// An `event-entry` (R2b), written by `svc-gateway`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EventEntry {
    /// Header.
    pub header: EntryHeader,
    /// `args_digest` carried in the header.
    pub args_digest: Digest,
    /// Digest of the ciphertext, computed by the caller (EQ8).
    pub ciphertext_digest: Digest,
    /// The event origin.
    pub origin: Verified<EventOrigin>,
}

/// A `stream-entry` (R4).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StreamEntry {
    /// Header.
    pub header: EntryHeader,
    /// Caller bundle named in the envelope.
    pub caller: CallerRef,
    /// Tool called.
    pub tool: ToolId,
    /// `args_digest` carried in the header.
    pub args_digest: Digest,
    /// Digest of the ciphertext, computed by the caller (EQ8).
    pub ciphertext_digest: Digest,
    /// The origin the entry carries.
    pub origin: Origin,
}

/// A call proof (annex 4.1, D58), verified under the stapled writer leaf.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CallProof {
    /// Stapled calling-broker leaf, verified.
    pub leaf: Verified<LeafCert>,
    /// Pod type in the SPIFFE ID of the `caller` claim.
    pub caller_pod: PodType,
    /// Caller bundle id and digest bound in the proof.
    pub caller_bundle: CallerRef,
    /// Team bound in the proof.
    pub team: Option<TeamId>,
    /// `target_pod_type`.
    pub target_pod_type: PodType,
    /// Tool.
    pub tool: ToolId,
    /// Tenant.
    pub tenant: TenantId,
    /// Hash of the call envelope bytes.
    pub req_digest: Digest,
    /// Digest of the carried origin bytes (`None` only for a global tool without origin).
    pub origin_digest: Option<Digest>,
    /// `jti` doubling as nonce.
    pub nonce: Jti,
    /// Issued at.
    pub iat: Secs,
    /// Expiry (at most 60 s after `iat`).
    pub exp: Secs,
}

/// A sync cross-pod call (R5). `origin` is `None` only for a `tenant_scoped`
/// false tool, which has no origin (annex 4.2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SyncCall {
    /// The call proof.
    pub proof: Verified<CallProof>,
    /// The carried origin, if any.
    pub origin: Option<Origin>,
    /// Digest of the carried origin bytes, computed by the verifier/caller (EQ8).
    pub origin_bytes_digest: Option<Digest>,
}

/// Evidence that gives a caller its own authority at `P` before a same-pod call (R6).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Authority {
    /// R1, R2b or R3 at `P`.
    Direct(Direct),
    /// R4: the caller reached `P` by stream entry (hop 2 base).
    Entry(Verified<StreamEntry>),
    /// R5: the caller reached `P` by sync call (hop 2 base).
    Call(Verified<SyncCall>),
}

/// Direct origin evidence at the requester `P` (R1, R2b, R3).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Direct {
    /// R1.
    User(Verified<UserOrigin>),
    /// R2b.
    EventEntry(Verified<EventEntry>),
    /// R3.
    Timer(Verified<TimerTick>),
}

/// An in-pod `hook` record over the authenticated Unix socket (R9).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HookRecord {
    /// Tenant the hook acts for.
    pub tenant: TenantId,
}

/// The evidence presented, one variant per row of annex 4.2.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Evidence {
    /// R1, R2b, R3: direct origin at the requester.
    Direct(Direct),
    /// R2a: INGEST at `svc-gateway`.
    EventIngest(Verified<EventOrigin>),
    /// R2c presented alone: a bare event token carries the origin only.
    BareEvent(Verified<EventOrigin>),
    /// R4.
    Stream(Verified<StreamEntry>),
    /// R5.
    Sync(Verified<SyncCall>),
    /// R6: same-pod call, the caller's own authority first.
    SamePod(Authority),
    /// R7.
    Job {
        /// Job row id.
        job_id: JobId,
        /// The purpose the requester names; must equal the row's kind.
        purpose: JobKind,
    },
    /// R8.
    Erase {
        /// Row id.
        row_id: JobId,
        /// Key-service MAC-verified `first_seen_at` (AMBIGUITY-18).
        first_seen_at: Verified<Secs>,
    },
    /// R9.
    Hook(Verified<HookRecord>),
}

/// One link of a claim: caller bundle id and digest, tool, team (annex 4.2).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Link {
    /// Caller.
    pub caller: CallerRef,
    /// Tool; `None` for R1 and R3 where no tool is called (AMBIGUITY-3).
    pub tool: Option<ToolId>,
    /// Team of the link.
    pub team: Option<TeamId>,
}

/// The requester's word: tenant, one or two links, and the scope it wants.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Claim {
    /// Request tenant.
    pub tenant: TenantId,
    /// One link (R1 to R5), two for hop 2 (R6); empty for R2a, R2b, R7 to R9.
    pub links: Vec<Link>,
    /// The scope requested (EQ7).
    pub scope: ScopeName,
    /// A peer pod type the receiving broker asserts. Never trusted; a mismatch with
    /// the call proof is refused (AMBIGUITY-17).
    pub claimed_peer_pod: Option<PodType>,
}

/// Which component is asking: a broker or the key service (`Unwrap`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    /// Broker B (note 03): sees the call envelope.
    Broker,
    /// The key service (note 02): cannot see the envelope; refuses `Unwrap` for global tools.
    KeyService,
}

/// Peer identity as established by `peer_identity` (annex 7).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PeerIdentity {
    /// Pod type from the SPIFFE ID.
    pub pod_type: PodType,
    /// The requester's own leaf `kid`, when it has one.
    pub leaf_kid: Option<Kid>,
}

/// The requester: who is asking and in which role.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Requester {
    /// Verified peer identity.
    pub identity: Verified<PeerIdentity>,
    /// Broker or key service.
    pub role: Role,
    /// Digest of the call envelope bytes; only a broker has it.
    pub envelope_digest: Option<Digest>,
    /// PostHog and env enablement of the hosting pod. Carried but never read by
    /// the table: it can only narrow locally, never widen (D59).
    pub local_enabled: BTreeSet<BundleId>,
}

/// Request-time inputs that are not signed state: the clock, the freshness of
/// the state read, and the nonces already spent.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Ctx {
    /// Server time now.
    pub now: Secs,
    /// Read freshness of the state.
    pub freshness: crate::state::Freshness,
    /// Nonces already used (call-proof replay).
    pub used_nonces: BTreeSet<Jti>,
}
