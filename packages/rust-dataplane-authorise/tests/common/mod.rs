//! Shared fixture world. One baseline state and one baseline scenario per row;
//! each test tweaks the raw inputs, then `run` builds the `Verified` wrappers
//! and calls `authorise`. Not part of the library: it plays the verifier.
#![allow(dead_code, clippy::unwrap_used, clippy::expect_used)]

use std::collections::{BTreeMap, BTreeSet};

use rust_dataplane_rust_dataplane_authorise::authorise;
use rust_dataplane_rust_dataplane_authorise::deny::{Deny, Rule, Scope};
use rust_dataplane_rust_dataplane_authorise::evidence::*;
use rust_dataplane_rust_dataplane_authorise::ids::*;
use rust_dataplane_rust_dataplane_authorise::state::*;
use rust_dataplane_rust_dataplane_authorise::verified::{KeyClass, Proof, Verified};

pub const NOW: Secs = 100_000;

pub fn leaf_v(k: &str, pod_type: &str, purposes: &[Purpose]) -> Verified<LeafCert> {
    Verified::assert_verified(
        leaf(k, pod_type, purposes),
        Proof::chain_verified(KeyClass::Cert, kid(k)),
    )
}
pub fn leaf_raw(k: &str, pod_type: &str, purposes: &[Purpose]) -> LeafCert {
    leaf(k, pod_type, purposes)
}
pub fn tenant(s: &str) -> TenantId {
    TenantId::new(s).unwrap()
}
pub fn team(s: &str) -> Option<TeamId> {
    Some(TeamId::new(s).unwrap())
}
pub fn pod(s: &str) -> PodType {
    PodType::new(s).unwrap()
}
pub fn bundle(s: &str) -> BundleId {
    BundleId::new(s).unwrap()
}
pub fn tool(s: &str) -> ToolId {
    ToolId::new(s).unwrap()
}
pub fn src(s: &str) -> SrcId {
    SrcId::new(s).unwrap()
}
pub fn rs(s: &str) -> RequiredScope {
    RequiredScope::new(s).unwrap()
}
pub fn kid(s: &str) -> Kid {
    Kid::new(s).unwrap()
}
pub fn jti(s: &str) -> Jti {
    Jti::new(s).unwrap()
}
pub fn d(n: u8) -> Digest {
    Digest::new([n; 64])
}
pub fn sc_b(s: &str) -> ScopeName {
    ScopeName::Bundle(bundle(s))
}
fn set<T: Ord>(v: impl IntoIterator<Item = T>) -> BTreeSet<T> {
    v.into_iter().collect()
}

/// The expected outcome of one table row.
#[derive(Debug, Clone, Copy)]
pub enum Expect {
    Ok,
    Deny(Rule, &'static str),
}

/// Asserts the result matches, including the deny reason substring, so a deny for
/// the wrong cause fails the test.
pub fn check(got: Result<Scope, Deny>, want: Expect) {
    match (got, want) {
        (Ok(_), Expect::Ok) => {}
        (Err(e), Expect::Deny(r, why)) => {
            assert_eq!(e.rule, r, "wrong rule: {e}");
            assert!(
                e.reason.contains(why),
                "reason {:?} lacks {:?}",
                e.reason,
                why
            );
        }
        (Ok(s), Expect::Deny(r, why)) => panic!("expected deny {r:?} ({why}), got Ok({s:?})"),
        (Err(e), Expect::Ok) => panic!("expected Ok, got {e}"),
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Which {
    R1,
    R2a,
    R2b,
    R2bWide,
    R3,
    R4,
    R4Event,
    R4Timer,
    R5,
    R5Event,
    R5Global,
    R6Direct,
    R6Hop2Entry,
    R6Hop2Call,
    R6Hop2Direct,
    R6Wide,
    R7,
    R8,
    R9,
    Bare,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OriginSel {
    User,
    Event,
    Timer,
    None,
}

fn leaf(k: &str, pod_type: &str, purposes: &[Purpose]) -> LeafCert {
    LeafCert {
        kid: kid(k),
        class: KeyClass::Cert,
        ca: false,
        purposes: purposes.iter().copied().collect(),
        pod_type: pod(pod_type),
        not_before: 0,
        not_after: 10_000_000,
    }
}

pub fn base_state() -> SignedState {
    let mut s = SignedState::empty(7);
    s.tenants = BTreeMap::from([
        (tenant("t1"), true),
        (tenant("t2"), true),
        (tenant("t-off"), false),
    ]);
    let bv = |id: &str, n: u8, class: Class, p: &str, stores: &[Store]| BundleVersion {
        id: bundle(id),
        digest: d(n),
        active: true,
        denied: false,
        class,
        pod_type: pod(p),
        dangerous: false,
        stores: stores.iter().copied().collect(),
    };
    s.bundles = vec![
        bv("app-a", 1, Class::App, "svc-a", &[Store::Cache]),
        bv("tool-b", 2, Class::Service, "svc-b", &[Store::Cache]),
        bv("glob-b", 3, Class::Service, "svc-b", &[]),
        bv("svc-s", 4, Class::Service, "svc-b", &[]),
        bv("svc-l", 5, Class::Service, "svc-b", &[]),
        bv("loc-b", 6, Class::Service, "svc-a", &[]),
        bv("gw-sub", 7, Class::Service, "svc-a", &[]),
    ];
    let tl = |id: &str, b: &str, kind: ToolKind, req: &str, pii: bool| ToolRow {
        id: tool(id),
        bundle: bundle(b),
        kind,
        returns_pii: pii,
        origin_kinds: set([OriginKind::User, OriginKind::Event, OriginKind::Timer]),
        max_queue_age: 300,
        required_scope: Some(rs(req)),
        active: true,
    };
    let sync = ToolKind::Tenant {
        delivery: Delivery::Sync,
        writes: false,
    };
    let asyn = ToolKind::Tenant {
        delivery: Delivery::Async,
        writes: false,
    };
    s.tools = vec![
        tl("tool-x", "tool-b", asyn.clone(), "x:call", false),
        tl("tool-y", "tool-b", sync.clone(), "y:call", false),
        tl("tool-pii", "tool-b", sync.clone(), "p:call", true),
        tl("tool-g", "glob-b", ToolKind::Global, "g:call", false),
        tl("tool-s", "svc-s", sync.clone(), "s:call", false),
        tl("tool-sa", "svc-s", asyn, "s:call", false),
        tl("tool-l", "svc-l", sync.clone(), "l:call", false),
        tl("tool-local", "loc-b", sync.clone(), "loc:call", false),
        tl("tool-wide", "loc-b", sync, "w:call", true),
    ];
    s.manifest_default = set(["tool-b", "glob-b", "svc-s", "svc-l", "loc-b", "gw-sub"].map(bundle));
    let gr = |caller: &str, n: u8, t: &str, req: &str| GrantRow {
        tenant: TenantSel::One(tenant("t1")),
        team: team("team-a"),
        caller: bundle(caller),
        bundle_digest: d(n),
        tool: tool(t),
        required_scope: rs(req),
        active: true,
        expires_at: None,
    };
    s.grants = vec![
        gr("app-a", 1, "tool-x", "x:call"),
        gr("app-a", 1, "tool-y", "y:call"),
        gr("app-a", 1, "tool-pii", "p:call"),
        gr("app-a", 1, "tool-g", "g:call"),
        gr("app-a", 1, "tool-s", "s:call"),
        gr("app-a", 1, "tool-sa", "s:call"),
        gr("app-a", 1, "tool-local", "loc:call"),
        GrantRow {
            tenant: TenantSel::One(tenant("t1")),
            team: None,
            caller: bundle("gw-sub"),
            bundle_digest: d(7),
            tool: tool("tool-wide"),
            required_scope: rs("w:call"),
            active: true,
            expires_at: None,
        },
        GrantRow {
            tenant: TenantSel::Any,
            team: None,
            caller: bundle("svc-s"),
            bundle_digest: d(4),
            tool: tool("tool-l"),
            required_scope: rs("l:call"),
            active: true,
            expires_at: None,
        },
    ];
    s.installs = vec![AppInstall {
        tenant: tenant("t1"),
        team: team("team-a"),
        app: bundle("app-a"),
        active: true,
    }];
    s.sources = vec![
        SourceRow {
            src: src("src-ui"),
            app: Some(bundle("app-a")),
            class: Class::App,
        },
        SourceRow {
            src: src("src-hook"),
            app: None,
            class: Class::App,
        },
        SourceRow {
            src: src("src-wide"),
            app: None,
            class: Class::Service,
        },
    ];
    s.integrations = vec![
        Integration {
            tenant: tenant("t1"),
            src: src("src-hook"),
            team: team("team-a"),
            deliver_to: set([pod("svc-a")]),
            active: true,
        },
        Integration {
            tenant: tenant("t1"),
            src: src("src-wide"),
            team: None,
            deliver_to: set([pod("svc-a")]),
            active: true,
        },
    ];
    s.subscriptions = vec![
        Subscription {
            tenant: TenantSel::One(tenant("t1")),
            bundle: bundle("app-a"),
            src: src("src-hook"),
            class: Class::App,
            active: true,
        },
        Subscription {
            tenant: TenantSel::Any,
            bundle: bundle("gw-sub"),
            src: src("src-wide"),
            class: Class::Service,
            active: true,
        },
    ];
    s.schedules = vec![Schedule {
        tenant: tenant("t1"),
        id: ScheduleId::new("sch-1").unwrap(),
        app: bundle("app-a"),
        team: team("team-a"),
    }];
    s.windows = vec![TimerWindow {
        schedule: ScheduleId::new("sch-1").unwrap(),
        tenant: tenant("t1"),
        pod_type: pod("svc-a"),
        cadence: Cadence::Interval {
            anchor: 98_940,
            interval_s: 60,
        },
        valid_from: 99_000,
        valid_until: 103_000,
        retired: false,
    }];
    let ent = |p: &str, scopes: Vec<ScopeName>, hooks: Vec<ScopeName>| Entitlement {
        pod_type: pod(p),
        tenant: tenant("t1"),
        scopes: scopes.into_iter().collect(),
        hook_scopes: hooks.into_iter().collect(),
        suspended: false,
    };
    s.entitlements = vec![
        ent(
            "svc-a",
            vec![
                sc_b("app-a"),
                sc_b("loc-b"),
                sc_b("gw-sub"),
                ScopeName::Cache,
                ScopeName::Stream,
            ],
            vec![ScopeName::Cache],
        ),
        ent(
            "svc-b",
            vec![
                sc_b("tool-b"),
                sc_b("glob-b"),
                sc_b("svc-s"),
                sc_b("svc-l"),
                ScopeName::Cache,
                ScopeName::Stream,
            ],
            vec![],
        ),
        ent("svc-gateway", vec![ScopeName::Stream], vec![]),
    ];
    s.jobs = vec![JobRow {
        id: JobId::new("job-1").unwrap(),
        tenant: tenant("t1"),
        kind: JobKind::Export,
        scopes: set([sc_b("app-a")]),
        subjects: vec![],
        entry_digests: vec![],
        epoch: 7,
        not_before: 1000,
        not_after: 300_000,
        status: RowStatus::Active,
    }];
    s.erasures = vec![EraseRow {
        id: JobId::new("er-1").unwrap(),
        tenant: tenant("t1"),
        scopes: set([sc_b("app-a")]),
        subjects: vec![],
        epoch: 7,
        not_before: 1000,
        not_after: 200_000,
        status: RowStatus::Active,
    }];
    s
}

/// One scenario: raw inputs for every evidence kind plus the claim and requester.
#[derive(Clone)]
pub struct Fx {
    pub which: Which,
    pub st: SignedState,
    pub now: Secs,
    pub freshness: Freshness,
    pub used_nonces: BTreeSet<Jti>,
    pub p: &'static str,
    pub role: Role,
    pub leaf_kid: Option<&'static str>,
    pub envelope: Digest,
    pub local_enabled: BTreeSet<BundleId>,
    pub claim: Claim,
    pub user: UserOrigin,
    pub user_class: KeyClass,
    pub event: EventOrigin,
    pub event_minter: LeafCert,
    pub event_proof_class: KeyClass,
    pub event_proof_kid: Option<&'static str>,
    pub tick: TimerTick,
    pub writer: LeafCert,
    pub hdr_signed_at: Secs,
    pub hdr_tenant: TenantId,
    pub hdr_team: Option<TeamId>,
    pub hdr_target: PodType,
    pub origin_digest: Digest,
    pub origin_bytes_digest: Digest,
    pub entry_caller: CallerRef,
    pub entry_tool: ToolId,
    pub args_digest: Digest,
    pub ct_digest: Digest,
    pub proof: CallProof,
    pub proof_class: KeyClass,
    pub sync_origin_bytes_digest: Option<Digest>,
    pub entry_proof_class: KeyClass,
    pub entry_proof_kid: Option<&'static str>,
    pub req_identity_proof: Proof,
    pub state_proof: Proof,
    pub origin_sel: OriginSel,
    pub job_purpose: JobKind,
    pub job_id: &'static str,
    pub first_seen: Secs,
    pub first_seen_proof: Proof,
    pub hook_tenant: TenantId,
    pub hook_proof: Proof,
}

fn link(c: &str, n: u8, t: Option<&str>, tm: Option<TeamId>) -> Link {
    Link {
        caller: CallerRef {
            id: bundle(c),
            digest: d(n),
        },
        tool: t.map(tool),
        team: tm,
    }
}

impl Fx {
    /// The baseline scenario for `which`: accepted unless a test tweaks it.
    pub fn new(which: Which) -> Self {
        let t1 = tenant("t1");
        let minter = leaf(
            "gw-leaf",
            "svc-gateway",
            &[Purpose::Writer, Purpose::EventMint],
        );
        let mut fx = Fx {
            which,
            st: base_state(),
            now: NOW,
            freshness: Freshness::Fresh,
            used_nonces: BTreeSet::new(),
            p: "svc-a",
            role: Role::Broker,
            leaf_kid: None,
            envelope: d(90),
            local_enabled: BTreeSet::new(),
            claim: Claim {
                tenant: t1.clone(),
                links: vec![],
                scope: sc_b("app-a"),
                claimed_peer_pod: None,
            },
            user: UserOrigin {
                tenant: t1.clone(),
                team: team("team-a"),
                app: bundle("app-a"),
                src: src("src-ui"),
                sub: SubjectId::new("sub-1").unwrap(),
                scopes: set([
                    "x:call", "y:call", "p:call", "g:call", "s:call", "l:call", "loc:call",
                ]
                .map(rs)),
                jti: jti("jti-1"),
                iat: NOW - 10,
                exp: NOW + 200,
            },
            user_class: KeyClass::Sts,
            event: EventOrigin {
                tenant: t1.clone(),
                src: src("src-hook"),
                team: team("team-a"),
                event_id: "ev-1".into(),
                jti: jti("jti-ev"),
                iat: NOW - 20,
                exp: NOW + 200,
                minter: Verified::assert_verified(
                    minter.clone(),
                    Proof::chain_verified(KeyClass::Cert, kid("gw-leaf")),
                ),
            },
            event_minter: minter.clone(),
            event_proof_class: KeyClass::Cert,
            event_proof_kid: None,
            tick: TimerTick {
                schedule: ScheduleId::new("sch-1").unwrap(),
                tick: 99_960,
            },
            writer: minter,
            hdr_signed_at: NOW - 10,
            hdr_tenant: t1.clone(),
            hdr_team: team("team-a"),
            hdr_target: pod("svc-a"),
            origin_digest: d(50),
            origin_bytes_digest: d(50),
            entry_caller: CallerRef {
                id: bundle("app-a"),
                digest: d(1),
            },
            entry_tool: tool("tool-x"),
            args_digest: d(60),
            ct_digest: d(60),
            proof: CallProof {
                leaf: Verified::assert_verified(
                    leaf("a-leaf", "svc-a", &[Purpose::Writer]),
                    Proof::chain_verified(KeyClass::Cert, kid("a-leaf")),
                ),
                caller_pod: pod("svc-a"),
                caller_bundle: CallerRef {
                    id: bundle("app-a"),
                    digest: d(1),
                },
                team: team("team-a"),
                target_pod_type: pod("svc-b"),
                tool: tool("tool-y"),
                tenant: t1.clone(),
                req_digest: d(90),
                origin_digest: Some(d(50)),
                nonce: jti("n-1"),
                iat: NOW - 5,
                exp: NOW + 50,
            },
            proof_class: KeyClass::Cert,
            sync_origin_bytes_digest: Some(d(50)),
            entry_proof_class: KeyClass::Cert,
            entry_proof_kid: None,
            req_identity_proof: Proof::peer_identity(),
            state_proof: Proof::state_row(),
            origin_sel: OriginSel::User,
            job_purpose: JobKind::Export,
            job_id: "job-1",
            first_seen: 1000,
            first_seen_proof: Proof::key_service_mac(),
            hook_tenant: t1,
            hook_proof: Proof::in_pod_socket(),
        };
        fx.configure();
        fx
    }

    fn configure(&mut self) {
        let a_leaf = leaf("a-leaf", "svc-a", &[Purpose::Writer]);
        match self.which {
            Which::R1 => self.claim.links = vec![link("app-a", 1, None, team("team-a"))],
            Which::R3 => {
                self.claim.links = vec![link("app-a", 1, None, team("team-a"))];
            }
            Which::R2a => {
                self.p = "svc-gateway";
                self.leaf_kid = Some("gw-leaf");
                self.claim.scope = ScopeName::Stream;
            }
            Which::R2b => {}
            Which::R2bWide => {
                self.event.src = src("src-wide");
                self.event.team = None;
                self.hdr_team = None;
                self.claim.scope = sc_b("gw-sub");
            }
            Which::Bare => {}
            Which::R4 | Which::R4Event | Which::R4Timer => {
                self.p = "svc-b";
                self.writer = a_leaf;
                self.hdr_target = pod("svc-b");
                self.claim.scope = sc_b("tool-b");
                self.claim.links = vec![link("app-a", 1, Some("tool-x"), team("team-a"))];
                self.origin_sel = match self.which {
                    Which::R4Event => OriginSel::Event,
                    Which::R4Timer => OriginSel::Timer,
                    _ => OriginSel::User,
                };
            }
            Which::R5 | Which::R5Event | Which::R5Global => {
                self.p = "svc-b";
                self.claim.scope = sc_b("tool-b");
                self.claim.links = vec![link("app-a", 1, Some("tool-y"), team("team-a"))];
                self.origin_sel = match self.which {
                    Which::R5Event => OriginSel::Event,
                    Which::R5Global => OriginSel::None,
                    _ => OriginSel::User,
                };
                if self.which == Which::R5Global {
                    self.claim.scope = sc_b("glob-b");
                    self.claim.links = vec![link("app-a", 1, Some("tool-g"), team("team-a"))];
                    self.proof.tool = tool("tool-g");
                    self.proof.origin_digest = None;
                    self.sync_origin_bytes_digest = None;
                }
            }
            Which::R6Direct => {
                self.claim.scope = sc_b("loc-b");
                self.claim.links = vec![link("app-a", 1, Some("tool-local"), team("team-a"))];
            }
            Which::R6Hop2Entry | Which::R6Hop2Call => {
                self.p = "svc-b";
                self.hdr_target = pod("svc-b");
                self.writer = a_leaf;
                self.claim.scope = sc_b("svc-l");
                let first = if self.which == Which::R6Hop2Entry {
                    "tool-sa"
                } else {
                    "tool-s"
                };
                self.entry_tool = tool(first);
                self.proof.tool = tool(first);
                self.claim.links = vec![
                    link("app-a", 1, Some(first), team("team-a")),
                    link("svc-s", 4, Some("tool-l"), None),
                ];
            }
            Which::R6Hop2Direct => {
                // App, service S and leaf L all hosted on svc-a, entered by a direct origin.
                for id in ["svc-s", "svc-l"] {
                    self.bundle_mut(id).pod_type = pod("svc-a");
                }
                self.st.entitlements[0].scopes.insert(sc_b("svc-l"));
                self.claim.scope = sc_b("svc-l");
                self.claim.links = vec![
                    link("app-a", 1, Some("tool-s"), team("team-a")),
                    link("svc-s", 4, Some("tool-l"), None),
                ];
            }
            Which::R6Wide => {
                self.event.src = src("src-wide");
                self.event.team = None;
                self.hdr_team = None;
                self.claim.scope = sc_b("loc-b");
                self.claim.links = vec![link("gw-sub", 7, Some("tool-wide"), None)];
            }
            Which::R7 => {
                self.role = Role::KeyService;
                self.claim.scope = sc_b("app-a");
            }
            Which::R8 => {
                self.role = Role::KeyService;
                self.claim.scope = sc_b("app-a");
                self.job_id = "er-1";
                self.first_seen = 1000;
            }
            Which::R9 => {
                self.claim.scope = ScopeName::Cache;
            }
        }
    }

    fn wrap<T>(v: T, p: Proof) -> Verified<T> {
        Verified::assert_verified(v, p)
    }

    fn writer_v(&self) -> Verified<LeafCert> {
        Self::wrap(
            self.writer.clone(),
            Proof::chain_verified(KeyClass::Cert, self.writer.kid.clone()),
        )
    }

    fn event_v(&self) -> Verified<EventOrigin> {
        let mut e = self.event.clone();
        e.minter = Self::wrap(
            self.event_minter.clone(),
            Proof::chain_verified(KeyClass::Cert, self.event_minter.kid.clone()),
        );
        let k = self
            .event_proof_kid
            .map(kid)
            .unwrap_or_else(|| self.event_minter.kid.clone());
        Self::wrap(e, Proof::chain_verified(self.event_proof_class, k))
    }

    fn user_v(&self) -> Verified<UserOrigin> {
        Self::wrap(
            self.user.clone(),
            Proof::chain_verified(self.user_class, kid("sts-1")),
        )
    }

    fn timer_v(&self) -> Verified<TimerTick> {
        Self::wrap(self.tick.clone(), Proof::state_row())
    }

    fn origin(&self) -> Option<Origin> {
        match self.origin_sel {
            OriginSel::User => Some(Origin::User(self.user_v())),
            OriginSel::Event => Some(Origin::Event(self.event_v())),
            OriginSel::Timer => Some(Origin::Timer(self.timer_v())),
            OriginSel::None => None,
        }
    }

    fn header(&self) -> EntryHeader {
        EntryHeader {
            writer: self.writer_v(),
            signed_at: self.hdr_signed_at,
            tenant: self.hdr_tenant.clone(),
            team: self.hdr_team.clone(),
            target_pod_type: self.hdr_target.clone(),
            origin_digest: self.origin_digest,
            origin_bytes_digest: self.origin_bytes_digest,
        }
    }

    fn entry_proof(&self) -> Proof {
        let k = self
            .entry_proof_kid
            .map(kid)
            .unwrap_or_else(|| self.writer.kid.clone());
        Proof::chain_verified(self.entry_proof_class, k)
    }

    fn stream_entry(&self) -> Verified<StreamEntry> {
        Self::wrap(
            StreamEntry {
                header: self.header(),
                caller: self.entry_caller.clone(),
                tool: self.entry_tool.clone(),
                args_digest: self.args_digest,
                ciphertext_digest: self.ct_digest,
                origin: self.origin().expect("stream entry needs an origin"),
            },
            self.entry_proof(),
        )
    }

    fn sync_call(&self) -> Verified<SyncCall> {
        let mut pr = self.proof.clone();
        let pk = pr.leaf.get().kid.clone();
        let leaf_v = pr.leaf.get().clone();
        pr.leaf = Self::wrap(leaf_v, Proof::chain_verified(KeyClass::Cert, pk.clone()));
        Self::wrap(
            SyncCall {
                proof: Self::wrap(pr, Proof::chain_verified(self.proof_class, pk)),
                origin: self.origin(),
                origin_bytes_digest: self.sync_origin_bytes_digest,
            },
            Proof::peer_identity(),
        )
    }

    fn direct(&self) -> Direct {
        match self.which {
            Which::R3 => Direct::Timer(self.timer_v()),
            Which::R6Hop2Direct if self.origin_sel == OriginSel::Timer => {
                Direct::Timer(self.timer_v())
            }
            Which::R6Hop2Direct if self.origin_sel == OriginSel::Event => {
                Direct::EventEntry(Self::wrap(
                    EventEntry {
                        header: self.header(),
                        args_digest: self.args_digest,
                        ciphertext_digest: self.ct_digest,
                        origin: self.event_v(),
                    },
                    self.entry_proof(),
                ))
            }
            Which::R2b | Which::R2bWide | Which::R6Wide => Direct::EventEntry(Self::wrap(
                EventEntry {
                    header: self.header(),
                    args_digest: self.args_digest,
                    ciphertext_digest: self.ct_digest,
                    origin: self.event_v(),
                },
                self.entry_proof(),
            )),
            _ => Direct::User(self.user_v()),
        }
    }

    pub fn evidence(&self) -> Evidence {
        match self.which {
            Which::R1 | Which::R2b | Which::R2bWide | Which::R3 => Evidence::Direct(self.direct()),
            Which::R2a => Evidence::EventIngest(self.event_v()),
            Which::Bare => Evidence::BareEvent(self.event_v()),
            Which::R4 | Which::R4Event | Which::R4Timer => Evidence::Stream(self.stream_entry()),
            Which::R5 | Which::R5Event | Which::R5Global => Evidence::Sync(self.sync_call()),
            Which::R6Direct | Which::R6Wide | Which::R6Hop2Direct => {
                Evidence::SamePod(Authority::Direct(self.direct()))
            }
            Which::R6Hop2Entry => Evidence::SamePod(Authority::Entry(self.stream_entry())),
            Which::R6Hop2Call => Evidence::SamePod(Authority::Call(self.sync_call())),
            Which::R7 => Evidence::Job {
                job_id: JobId::new(self.job_id).unwrap(),
                purpose: self.job_purpose,
            },
            Which::R8 => Evidence::Erase {
                row_id: JobId::new(self.job_id).unwrap(),
                first_seen_at: Self::wrap(self.first_seen, self.first_seen_proof.clone()),
            },
            Which::R9 => Evidence::Hook(Self::wrap(
                HookRecord {
                    tenant: self.hook_tenant.clone(),
                },
                self.hook_proof.clone(),
            )),
        }
    }

    pub fn run(&self) -> Result<Scope, Deny> {
        let req = Requester {
            identity: Verified::assert_verified(
                PeerIdentity {
                    pod_type: pod(self.p),
                    leaf_kid: self.leaf_kid.map(kid),
                },
                self.req_identity_proof.clone(),
            ),
            role: self.role,
            envelope_digest: Some(self.envelope),
            local_enabled: self.local_enabled.clone(),
        };
        let ctx = Ctx {
            now: self.now,
            freshness: self.freshness,
            used_nonces: self.used_nonces.clone(),
        };
        authorise(
            &self.evidence(),
            &self.claim,
            &req,
            &Verified::assert_verified(self.st.clone(), self.state_proof.clone()),
            &ctx,
        )
    }

    // ---- state tweak helpers ----

    pub fn bundle_mut(&mut self, id: &str) -> &mut BundleVersion {
        self.st
            .bundles
            .iter_mut()
            .find(|b| b.id.as_str() == id)
            .unwrap()
    }
    pub fn tool_mut(&mut self, id: &str) -> &mut ToolRow {
        self.st
            .tools
            .iter_mut()
            .find(|t| t.id.as_str() == id)
            .unwrap()
    }
}

/// Test-only clone-with-new-caller for grants.
pub trait GrantExt {
    fn with_caller(self, caller: &str, digest: u8) -> Self;
}
impl GrantExt for GrantRow {
    fn with_caller(mut self, caller: &str, digest: u8) -> Self {
        self.caller = bundle(caller);
        self.bundle_digest = d(digest);
        self
    }
}

/// Turns an R4Event or R5Event scenario into one rooted at the service-class
/// tenant-wide source `src-wide`, with `gw-sub` as caller of `tool_id`.
pub fn service_rooted(f: &mut Fx, tool_id: &str, required: &str) {
    f.event.src = src("src-wide");
    f.event.team = None;
    f.hdr_team = None;
    f.claim.links = vec![link("gw-sub", 7, Some(tool_id), None)];
    f.entry_caller = CallerRef {
        id: bundle("gw-sub"),
        digest: d(7),
    };
    f.entry_tool = tool(tool_id);
    f.proof.tool = tool(tool_id);
    f.proof.caller_bundle = CallerRef {
        id: bundle("gw-sub"),
        digest: d(7),
    };
    f.proof.team = None;
    f.st.grants.push(GrantRow {
        tenant: TenantSel::One(tenant("t1")),
        team: None,
        caller: bundle("gw-sub"),
        bundle_digest: d(7),
        tool: tool(tool_id),
        required_scope: rs(required),
        active: true,
        expires_at: None,
    });
}

/// A hop-1 link to the global tool, used to build a first hop that has no origin.
pub fn global_first_link() -> Link {
    link("app-a", 1, Some("tool-g"), team("team-a"))
}
