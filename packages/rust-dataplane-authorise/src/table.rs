//! The one decision function. Each row of annex 4.2 is one private function
//! below; every equality of annex 4.3 is a small helper the rows call, so no row
//! keeps a private copy of a check (the design rule of annex round 5).

use std::collections::BTreeSet;

use crate::deny::{Deny, Rule, Scope};
use crate::evidence::*;
use crate::ids::*;
use crate::state::*;
use crate::verified::{KeyClass, Proof, Verified, VerifiedBy};

/// Clock skew, 5 s everywhere (annex 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const SKEW: Secs = 5;
/// Inbound event queue age (annex 5, EQ9 "events 300 s").
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const EVENT_QUEUE_AGE: Secs = 300;
/// Cap on any tool `max_queue_age` (annex 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const QUEUE_AGE_CAP: Secs = 3600;
/// Timer tick usable until 60 s after due (annex 4.1, 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const TICK_GRACE: Secs = 60;
/// `user` origin lifetime (annex 4.1).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const USER_TOKEN_LIFETIME: Secs = 300;
/// `event` origin lifetime (annex 4.1).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const EVENT_TOKEN_LIFETIME: Secs = 420;
/// Call proof lifetime (annex 4.1).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const PROOF_LIFETIME: Secs = 60;
/// QUIET bound (annex 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const QUIET_BOUND: Secs = 3600;
/// BLIND and WITHHELD bound (annex 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const BLIND_BOUND: Secs = 300;
/// BLIND and WITHHELD bound for `dangerous` scopes (annex 5).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const BLIND_BOUND_DANGEROUS: Secs = 30;
/// The pod type that mints and ingests events (annex 4.2 R2).
/// Fixed for the prototype; the real value is env-configurable (annex 5).
pub const GATEWAY_POD: &str = "svc-gateway";
/// The pod type authorised to execute `RotateKek` jobs (annex 4.2 R7).
pub const OPERATOR_POD: &str = "operator";

type R<T> = Result<T, Deny>;

fn deny<T>(rule: Rule, reason: &'static str) -> R<T> {
    Err(Deny::new(rule, reason))
}

/// Decides whether `evidence`, the `claim` and the `requester` authorise the
/// requested scope against `state` at `ctx.now`. Returns the authorised scope or
/// a [`Deny`] naming the first row or equality that failed. Pure: no I/O.
pub fn authorise(
    evidence: &Evidence,
    claim: &Claim,
    requester: &Requester,
    state: &Verified<SignedState>,
    ctx: &Ctx,
) -> Result<Scope, Deny> {
    if requester.identity.proof().by() != &VerifiedBy::PeerIdentity {
        return deny(
            Rule::Claim,
            "requester identity must be verified by peer_identity",
        );
    }
    if state.proof().by() != &VerifiedBy::StateRow {
        return deny(Rule::Claim, "signed state must be verified as a state row");
    }
    let e = Env {
        st: state.get(),
        claim,
        req: requester,
        ctx,
        p: &requester.identity.get().pod_type,
    };
    let out = e.dispatch(evidence)?;
    e.freshness(out.scope.row, out.dangerous, out.gate)?;
    Ok(out.scope)
}

/// A finished row result before the freshness gate.
struct Out {
    scope: Scope,
    dangerous: bool,
    gate: Gate,
}

/// Which read-freshness rule applies to a row (annex 5, per RPC).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Gate {
    /// No freshness dependency (R9, a native in-pod flow).
    None,
    /// The broker rule: QUIET 1 h, BLIND or WITHHELD 300 s, 30 s for `dangerous` (R1 to R6).
    Broker,
    /// FRESH only, so a cancel is seen (R7, R8).
    Fresh,
}

/// Facts about the root origin that later checks (EQ6, EQ10) need.
struct Facts {
    kind: OriginKind,
    app_class: bool,
    user_scopes: Option<BTreeSet<RequiredScope>>,
}

/// The result of verifying one call link (cross-pod or same-pod).
struct CallOut<'a> {
    tool_bundle: &'a BundleVersion,
    facts: Option<Facts>,
    global: bool,
    dangerous: bool,
}

struct Env<'a> {
    st: &'a SignedState,
    claim: &'a Claim,
    req: &'a Requester,
    ctx: &'a Ctx,
    p: &'a PodType,
}

fn valid_at(iat: Secs, exp: Secs, at: Secs, max_life: Secs) -> bool {
    let Some(life) = exp.checked_sub(iat) else {
        return false;
    };
    let Some(lo) = iat.checked_sub(SKEW) else {
        return false;
    };
    let Some(hi) = exp.checked_add(SKEW) else {
        return false;
    };
    exp >= iat && life <= max_life && lo <= at && at <= hi
}

/// `scopeset(b)`: the bundle scope plus its declared platform stores, only if
/// the requester pod type hosts the bundle (annex 4.2).
fn scopeset(b: &BundleVersion, p: &PodType) -> BTreeSet<ScopeName> {
    let mut s = BTreeSet::new();
    if &b.pod_type == p {
        s.insert(ScopeName::Bundle(b.id.clone()));
        for st in &b.stores {
            s.insert(match st {
                Store::Stream => ScopeName::Stream,
                Store::Cache => ScopeName::Cache,
            });
        }
    }
    s
}

/// Scope set for a tool call result: strips platform stores (`Stream`/`Cache`)
/// when the tool is global (`tenant_scoped = false`).
fn call_scopeset(out: &CallOut<'_>, p: &PodType) -> BTreeSet<ScopeName> {
    if out.global {
        if &out.tool_bundle.pod_type == p {
            BTreeSet::from([ScopeName::Bundle(out.tool_bundle.id.clone())])
        } else {
            BTreeSet::new()
        }
    } else {
        scopeset(out.tool_bundle, p)
    }
}

impl<'a> Env<'a> {
    fn dispatch(&self, ev: &Evidence) -> R<Out> {
        match ev {
            Evidence::Direct(Direct::User(v)) => self.r1(v),
            Evidence::Direct(Direct::EventEntry(v)) => self.r2b(v),
            Evidence::Direct(Direct::Timer(v)) => self.r3(v),
            Evidence::EventIngest(v) => self.r2a(v),
            // AMBIGUITY-5: R2c authorises "the origin only"; alone it has no scope to give.
            Evidence::BareEvent(_) => deny(
                Rule::R2,
                "a bare event token carries the origin only, never a scope",
            ),
            Evidence::Stream(v) => self.r4(v),
            Evidence::Sync(v) => self.r5(v),
            Evidence::SamePod(a) => self.r6(a),
            Evidence::Job { job_id, purpose } => self.r7(job_id, *purpose),
            Evidence::Erase {
                row_id,
                first_seen_at,
            } => self.r8(row_id, first_seen_at),
            Evidence::Hook(v) => self.r9(v),
        }
    }

    /// AMBIGUITY-7 (resolved, round 7): freshness is applied per RPC as annex 5 lists it.
    /// R7 and R8 need FRESH, R1 to R6 the broker rule, R9 (native, in-pod) none.
    /// D45: QUIET 1h cap (`head_age <= QUIET_BOUND`) applies to Blind and Withheld as well.
    fn freshness(&self, row: Rule, dangerous: bool, gate: Gate) -> R<()> {
        let strict = gate == Gate::Fresh;
        if gate == Gate::None {
            return Ok(());
        }
        let ok = match self.ctx.freshness {
            Freshness::Fresh => true,
            _ if strict => false,
            Freshness::Quiet { head_age } => (0..=QUIET_BOUND).contains(&head_age),
            Freshness::Blind { read_age, head_age }
            | Freshness::Withheld { read_age, head_age } => {
                let bound = if dangerous {
                    BLIND_BOUND_DANGEROUS
                } else {
                    BLIND_BOUND
                };
                (0..=bound).contains(&read_age) && (0..=QUIET_BOUND).contains(&head_age)
            }
        };
        if ok {
            Ok(())
        } else if strict {
            deny(row, "state is not FRESH; this row needs a fresh read")
        } else {
            deny(Rule::Freshness, "state age exceeds the freshness bound")
        }
    }

    fn tenant_eq(&self, t: &TenantId) -> R<()> {
        if t != &self.claim.tenant {
            return deny(Rule::Eq1, "tenant differs from the request tenant");
        }
        if !self.st.tenant_active(t) {
            return deny(Rule::Eq1, "tenant is not active");
        }
        Ok(())
    }

    fn caller_eq(&self, c: &CallerRef) -> R<&'a BundleVersion> {
        match self.st.live_bundle(&c.id) {
            Some(b) if b.digest == c.digest => Ok(b),
            Some(_) => deny(
                Rule::Eq3,
                "caller digest differs from the active bundle-version",
            ),
            None => deny(Rule::Eq3, "caller has no active, undenied bundle-version"),
        }
    }

    fn leaf_ok(&self, row: Rule, c: &Verified<LeafCert>, purpose: Purpose, at: Secs) -> R<()> {
        let leaf = c.get();
        if leaf.class != KeyClass::Cert || c.proof().chain_class() != Some(KeyClass::Cert) {
            return deny(row, "leaf cert is not of class cert");
        }
        if leaf.ca {
            return deny(row, "a CA cert cannot act as a leaf");
        }
        if !leaf.purposes.contains(&purpose) {
            return deny(row, "leaf lacks the required purpose");
        }
        let Some(lo) = leaf.not_before.checked_sub(SKEW) else {
            return deny(row, "leaf cert time overflow");
        };
        let Some(hi) = leaf.not_after.checked_add(SKEW) else {
            return deny(row, "leaf cert time overflow");
        };
        if at < lo || at > hi {
            return deny(row, "leaf cert not valid at the checked time");
        }
        if self.st.denied_kids.contains(&leaf.kid) {
            return deny(row, "leaf kid is denied");
        }
        Ok(())
    }

    fn eq7(&self, set: &BTreeSet<ScopeName>) -> R<()> {
        if !set.contains(&self.claim.scope) {
            return deny(Rule::Eq7, "requested scope is not in the authorised set");
        }
        self.entitled(&self.claim.tenant, &self.claim.scope, Rule::Eq7)
    }

    fn entitled(&self, tenant: &TenantId, scope: &ScopeName, rule: Rule) -> R<()> {
        let held = self.st.entitlements.iter().any(|en| {
            &en.pod_type == self.p
                && &en.tenant == tenant
                && !en.suspended
                && en.scopes.contains(scope)
        });
        if held {
            Ok(())
        } else {
            deny(
                rule,
                "requester pod type holds no active entitlement for the scope",
            )
        }
    }

    fn finish(
        &self,
        row: Rule,
        team: &Option<TeamId>,
        caller: Option<&BundleVersion>,
        tool: Option<&ToolId>,
        set: BTreeSet<ScopeName>,
        dangerous: bool,
    ) -> R<Out> {
        self.eq7(&set)?;
        Ok(Out {
            scope: Scope {
                row,
                tenant: self.claim.tenant.clone(),
                team: team.clone(),
                caller: caller.map(|c| c.id.clone()),
                tool: tool.cloned(),
                scopes: set,
                granted: self.claim.scope.clone(),
            },
            dangerous,
            gate: Gate::Broker,
        })
    }

    // ---- origin verification, shared by R1 to R6 ----

    fn verify_origin(
        &self,
        o: &Origin,
        at: Secs,
        target: &PodType,
        caller: &BundleVersion,
        team: &Option<TeamId>,
        row: Rule,
    ) -> R<Facts> {
        match o {
            Origin::User(v) => self.verify_user(v, at, target, caller, team, row),
            Origin::Timer(v) => self.verify_timer(v, at, target, caller, team, row),
            Origin::Event(v) => {
                let (integ, src) = self.event_base(v, at)?;
                self.event_caller(integ, src, caller, team, target)?;
                Ok(Facts {
                    kind: OriginKind::Event,
                    app_class: src.class == Class::App,
                    user_scopes: None,
                })
            }
        }
    }

    fn verify_user(
        &self,
        v: &Verified<UserOrigin>,
        at: Secs,
        target: &PodType,
        caller: &BundleVersion,
        team: &Option<TeamId>,
        row: Rule,
    ) -> R<Facts> {
        let u = v.get();
        let VerifiedBy::Chain {
            class: KeyClass::Sts,
            kid,
        } = v.proof().by()
        else {
            return deny(row, "user origin must be verified under the sts key class");
        };
        if self.st.denied_kids.contains(kid) {
            return deny(row, "user origin signing kid is denied");
        }
        if !valid_at(u.iat, u.exp, at, USER_TOKEN_LIFETIME) {
            return deny(Rule::Eq9, "user origin not valid at the checked time");
        }
        self.tenant_eq(&u.tenant)?;
        if &u.team != team {
            return deny(Rule::Eq2, "link team differs from the origin team");
        }
        if u.app != caller.id {
            return deny(Rule::Eq3, "origin app differs from the caller");
        }
        // AMBIGUITY-19: EQ4 "peer hosts caller" and EQ5 "pods hosting app" are one check for
        // user origins; it is reported as EQ5 here, so the named equality is implementation-defined.
        if &caller.pod_type != target {
            return deny(Rule::Eq5, "target pod type does not host the origin app");
        }
        if !self.st.install_active(&u.tenant, &u.team, &u.app) {
            return deny(row, "no active app-install for (tenant, team, app)");
        }
        if !self
            .st
            .sources
            .iter()
            .any(|s| s.app.as_ref() == Some(&u.app) && s.src == u.src)
        {
            return deny(row, "(app, src) is not a source row");
        }
        Ok(Facts {
            kind: OriginKind::User,
            app_class: true,
            user_scopes: Some(u.scopes.clone()),
        })
    }

    fn verify_timer(
        &self,
        v: &Verified<TimerTick>,
        at: Secs,
        target: &PodType,
        caller: &BundleVersion,
        team: &Option<TeamId>,
        row: Rule,
    ) -> R<Facts> {
        let t = v.get();
        if v.proof().by() != &VerifiedBy::StateRow {
            return deny(
                row,
                "a timer origin is evidenced by a signed window row, not a token",
            );
        }
        let Some(sched) = self.st.schedules.iter().find(|s| s.id == t.schedule) else {
            return deny(row, "no such schedule row");
        };
        self.tenant_eq(&sched.tenant)?;
        let mut sched_windows = self
            .st
            .windows
            .iter()
            .filter(|w| w.schedule == t.schedule && w.tenant == sched.tenant)
            .peekable();
        if sched_windows.peek().is_none() {
            return deny(row, "no window row for the schedule");
        }
        let active_windows: Vec<&TimerWindow> = sched_windows.filter(|w| !w.retired).collect();
        if active_windows.is_empty() {
            return deny(row, "the window is retired");
        }
        let Some(w) = active_windows
            .iter()
            .copied()
            .find(|w| {
                t.tick >= w.valid_from && t.tick <= w.valid_until && w.cadence.is_tick(t.tick)
            })
            .or_else(|| {
                active_windows
                    .iter()
                    .copied()
                    .find(|w| t.tick >= w.valid_from && t.tick <= w.valid_until)
            })
        else {
            return deny(
                row,
                "tick is not on the window's cadence inside valid_from..valid_until",
            );
        };
        if &w.pod_type != target {
            return deny(
                Rule::Eq5,
                "window pod type differs from the target pod type",
            );
        }
        let on_cadence = w.cadence.is_tick(t.tick);
        if !on_cadence || t.tick < w.valid_from || t.tick > w.valid_until {
            return deny(
                row,
                "tick is not on the window's cadence inside valid_from..valid_until",
            );
        }
        let Some(tick_lo) = t.tick.checked_sub(SKEW) else {
            return deny(Rule::Eq9, "tick time overflow");
        };
        let Some(tick_hi) = t
            .tick
            .checked_add(TICK_GRACE)
            .and_then(|x| x.checked_add(SKEW))
        else {
            return deny(Rule::Eq9, "tick time overflow");
        };
        let Some(ret_hi) = w.valid_until.checked_add(self.st.window_retention) else {
            return deny(Rule::Eq9, "window retention overflow");
        };
        // AMBIGUITY-6 (resolved, round 6: cadence uses the schedule's anchor or cron, note 01 6.5):
        // intersection of EQ9, annex 5 "usable from valid_from" and retention.
        if at < tick_lo || at > tick_hi || at < w.valid_from || at > ret_hi {
            return deny(Rule::Eq9, "tick not usable at the checked time");
        }
        if &sched.team != team {
            return deny(Rule::Eq2, "link team differs from the schedule team");
        }
        if sched.app != caller.id {
            return deny(Rule::Eq3, "schedule app differs from the caller");
        }
        if !self
            .st
            .install_active(&sched.tenant, &sched.team, &sched.app)
        {
            return deny(row, "no active app-install for the schedule's app");
        }
        Ok(Facts {
            kind: OriginKind::Timer,
            app_class: true,
            user_scopes: None,
        })
    }

    /// Checks the token, minter leaf and integration of an event origin (R2 common part).
    fn event_base(
        &self,
        v: &Verified<EventOrigin>,
        at: Secs,
    ) -> R<(&'a Integration, &'a SourceRow)> {
        let ev = v.get();
        match v.proof().by() {
            VerifiedBy::Chain {
                class: KeyClass::Cert,
                kid,
            } if *kid == ev.minter.get().kid => {}
            _ => {
                return deny(
                    Rule::R2,
                    "event token is not signed by its minter leaf of class cert",
                );
            }
        }
        if ev.event_id.is_empty()
            || ev.event_id.len() > 256
            || !ev.event_id.bytes().all(|b| b.is_ascii_graphic())
        {
            return deny(Rule::R2, "event_id is invalid");
        }
        self.leaf_ok(Rule::R2, &ev.minter, Purpose::EventMint, at)?;
        if ev.minter.get().pod_type.as_str() != GATEWAY_POD {
            return deny(Rule::R2, "event minter leaf is not on svc-gateway");
        }
        if !valid_at(ev.iat, ev.exp, at, EVENT_TOKEN_LIFETIME) {
            return deny(Rule::Eq9, "event origin not valid at the checked time");
        }
        self.tenant_eq(&ev.tenant)?;
        let Some(integ) = self
            .st
            .integrations
            .iter()
            .find(|i| i.active && i.tenant == ev.tenant && i.src == ev.src)
        else {
            return deny(Rule::R2, "no active integration for (tenant, src)");
        };
        if ev.team != integ.team {
            return deny(Rule::Eq2, "event team differs from the integration's team");
        }
        // AMBIGUITY-12: event sources are found by `src` alone.
        let Some(src) = self
            .st
            .sources
            .iter()
            .find(|s| s.src == ev.src && s.app.is_none())
        else {
            return deny(Rule::R2, "no source row for the event src");
        };
        Ok((integ, src))
    }

    /// EQ2, EQ3 and EQ5 for one subscriber of an event (AMBIGUITY-14, resolved round 7:
    /// a service-class subscriber always runs with an empty link team; an app-class one
    /// must match the integration's team and never serves a tenant-wide integration).
    fn event_caller(
        &self,
        integ: &Integration,
        src: &SourceRow,
        caller: &BundleVersion,
        team: &Option<TeamId>,
        target: &PodType,
    ) -> R<()> {
        let team_ok = match caller.class {
            Class::Service => team.is_none(),
            Class::App => &integ.team == team,
        };
        if !team_ok {
            return deny(Rule::Eq2, "link team differs from the integration's team");
        }
        let sub_ok = self.st.subscriptions.iter().any(|s| {
            s.active
                && s.bundle == caller.id
                && s.src == integ.src
                && s.class == src.class
                && match &s.tenant {
                    TenantSel::One(t) => *t == integ.tenant,
                    TenantSel::Any => s.class == Class::Service,
                }
        });
        if !sub_ok || caller.class != src.class {
            return deny(
                Rule::Eq3,
                "caller has no subscription of the source's class",
            );
        }
        match (&integ.team, caller.class) {
            (None, Class::Service) => {}
            (None, Class::App) => {
                return deny(
                    Rule::Eq2,
                    "a tenant-wide integration admits service-class subscribers only",
                );
            }
            (Some(_), Class::Service) => {}
            (Some(t), Class::App) => {
                if !self
                    .st
                    .install_active(&integ.tenant, &Some(t.clone()), &caller.id)
                {
                    return deny(
                        Rule::Eq2,
                        "no active app-install for the subscriber in the integration's team",
                    );
                }
            }
        }
        if !integ.deliver_to.contains(target) {
            return deny(Rule::Eq5, "target pod type is not in deliver_to");
        }
        Ok(())
    }

    fn event_entry_ok(&self, v: &Verified<EventEntry>) -> R<(&'a Integration, &'a SourceRow)> {
        let entry = v.get();
        self.header_ok(
            v.proof(),
            &entry.header,
            Rule::R2,
            EVENT_QUEUE_AGE,
            Some(GATEWAY_POD),
        )?;
        if entry.ciphertext_digest != entry.args_digest {
            return deny(Rule::Eq8, "hash of the ciphertext differs from args_digest");
        }
        let (integ, src) = self.event_base(&entry.origin, entry.header.signed_at)?;
        if entry.header.team != integ.team {
            return deny(Rule::Eq2, "header team differs from the integration's team");
        }
        Ok((integ, src))
    }

    fn direct_facts(&self, d: &Direct, caller: &BundleVersion, team: &Option<TeamId>) -> R<Facts> {
        match d {
            Direct::User(v) => self.verify_user(v, self.ctx.now, self.p, caller, team, Rule::R1),
            Direct::Timer(v) => self.verify_timer(v, self.ctx.now, self.p, caller, team, Rule::R3),
            Direct::EventEntry(v) => {
                let (integ, src) = self.event_entry_ok(v)?;
                self.event_caller(integ, src, caller, team, self.p)?;
                Ok(Facts {
                    kind: OriginKind::Event,
                    app_class: src.class == Class::App,
                    user_scopes: None,
                })
            }
        }
    }

    /// Outer entry signature, writer cert, EQ8 origin digest, EQ9 entry age, EQ5 target
    /// and EQ1 tenant of an entry header. Returns the writer pod type `W`.
    fn header_ok(
        &self,
        entry_proof: &Proof,
        h: &EntryHeader,
        row: Rule,
        max_age: Secs,
        writer_pod: Option<&str>,
    ) -> R<PodType> {
        match entry_proof.by() {
            VerifiedBy::Chain {
                class: KeyClass::Cert,
                kid,
            } if *kid == h.writer.get().kid => {}
            _ => {
                return deny(row, "entry is not signed by its writer leaf of class cert");
            }
        }
        self.leaf_ok(row, &h.writer, Purpose::Writer, h.signed_at)?;
        let w = h.writer.get().pod_type.clone();
        if writer_pod.is_some_and(|only| w.as_str() != only) {
            return deny(
                row,
                "writer is not on the pod type this entry kind requires",
            );
        }
        let Some(max_signed) = self.ctx.now.checked_add(SKEW) else {
            return deny(Rule::Eq9, "entry time overflow");
        };
        let Some(age) = self.ctx.now.checked_sub(h.signed_at) else {
            return deny(Rule::Eq9, "entry time overflow");
        };
        if h.signed_at > max_signed || age > max_age {
            return deny(Rule::Eq9, "entry age is outside the queue age");
        }
        if h.origin_bytes_digest != h.origin_digest {
            return deny(
                Rule::Eq8,
                "hash of the origin bytes differs from origin_digest",
            );
        }
        if &h.target_pod_type != self.p {
            return deny(
                Rule::Eq5,
                "entry target_pod_type differs from the requester",
            );
        }
        self.tenant_eq(&h.tenant)?;
        Ok(w)
    }

    // ---- EQ4, EQ6, EQ10 for one call link ----

    #[allow(clippy::too_many_arguments)]
    fn call_checks(
        &self,
        row: Rule,
        link: &Link,
        caller: &'a BundleVersion,
        peer: &PodType,
        facts: Option<Facts>,
        delivery: Delivery,
        hop2: bool,
        cross_pod: bool,
    ) -> R<CallOut<'a>> {
        let Some(tool_id) = link.tool.as_ref() else {
            return deny(Rule::Claim, "a call link must name a tool");
        };
        let Some(tool) = self.st.tool(tool_id).filter(|t| t.active) else {
            return deny(Rule::Eq4, "tool is unknown or not active");
        };
        let Some(tb) = self.st.live_bundle(&tool.bundle) else {
            return deny(Rule::Eq4, "the tool's bundle has no active bundle-version");
        };
        if &tb.pod_type != self.p {
            return deny(Rule::Eq4, "requester does not host the tool's bundle");
        }
        // D59: only signed rows; `Requester::local_enabled` is never consulted.
        if !self.st.signed_enabled(&tb.id) {
            return deny(Rule::Eq4, "bundle is not enabled by signed rows");
        }
        if caller.class == Class::Service && !self.st.signed_enabled(&caller.id) {
            return deny(
                Rule::Eq4,
                "caller service bundle is not enabled by signed rows",
            );
        }
        if &caller.pod_type != peer {
            return deny(
                Rule::Eq4,
                "peer or writer pod type does not host the caller",
            );
        }
        let delivery_ok = matches!(
            (delivery, &tool.kind),
            (
                Delivery::Async,
                ToolKind::Tenant {
                    delivery: Delivery::Async,
                    ..
                }
            ) | (
                Delivery::Sync,
                ToolKind::Tenant {
                    delivery: Delivery::Sync,
                    ..
                } | ToolKind::Global
            )
        );
        if !delivery_ok {
            return deny(row, "tool delivery mode does not match the row");
        }
        let global = tool.kind == ToolKind::Global;
        if global && self.req.role == Role::KeyService {
            return deny(
                row,
                "Unwrap is refused for a tenant_scoped=false tool (D58)",
            );
        }
        self.grant_eq(link, caller, tool, hop2)?;
        if let Some(f) = &facts {
            if !tool.origin_kinds.contains(&f.kind) {
                return deny(Rule::Eq6, "origin kind is not in the tool's origin_kinds");
            }
            let missing = match (&f.user_scopes, &tool.required_scope) {
                (Some(sc), Some(rs)) => !sc.contains(rs),
                _ => false,
            };
            if missing {
                return deny(Rule::Eq6, "required_scope is not in the user token scopes");
            }
            if tool.returns_pii && f.app_class {
                return deny(
                    Rule::Eq10,
                    "returns_pii tool in a chain rooted at an app-class origin",
                );
            }
        }
        // AMBIGUITY-9: "across pods" and "app-class root" read as two independent refusals;
        // "hop-2 leaf" is read as the callee L; depth counts links, not pods.
        if tool.returns_pii && cross_pod {
            return deny(Rule::Eq10, "returns_pii tool refused across pods");
        }
        Ok(CallOut {
            tool_bundle: tb,
            facts,
            global,
            dangerous: tb.dangerous || caller.dangerous,
        })
    }

    /// EQ6: an active, unexpired `tool.call` grant naming the tool's `required_scope`.
    /// Hop 2 accepts only the global service grant (tenant `*`, empty team).
    /// AMBIGUITY-2: the grant must also bind the caller's current digest, because the
    /// approval token binds `bundle_digest`; EQ6 itself is silent on it.
    fn grant_eq(&self, link: &Link, caller: &BundleVersion, tool: &ToolRow, hop2: bool) -> R<()> {
        let Some(rs) = tool.required_scope.as_ref() else {
            return deny(Rule::Eq6, "tool declares no required_scope");
        };
        let found = self.st.grants.iter().any(|g| {
            g.active
                && g.expires_at.is_none_or(|exp| self.ctx.now <= exp)
                && g.caller == caller.id
                && g.tool == tool.id
                && g.bundle_digest == caller.digest
                && g.team == link.team
                && &g.required_scope == rs
                && match &g.tenant {
                    TenantSel::One(t) => !hop2 && *t == self.claim.tenant,
                    TenantSel::Any => caller.class == Class::Service && link.team.is_none(),
                }
        });
        if found {
            Ok(())
        } else {
            deny(
                Rule::Eq6,
                "no active tool.call grant for (tenant, team, caller) to the tool",
            )
        }
    }

    // ---- rows ----

    fn one_link(&self) -> R<&'a Link> {
        match self.claim.links.as_slice() {
            [l] => Ok(l),
            [] => deny(Rule::Claim, "this row needs exactly one claim link"),
            _ => deny(
                Rule::Eq10,
                "chain depth is at most 2; this row takes one link",
            ),
        }
    }

    fn no_links(&self) -> R<()> {
        if self.claim.links.is_empty() {
            Ok(())
        } else {
            deny(Rule::Claim, "this row carries no claim link")
        }
    }

    fn r1(&self, v: &Verified<UserOrigin>) -> R<Out> {
        let link = self.one_link()?;
        // AMBIGUITY-3: R1 cites no EQ4/EQ6, so a tool in the link cannot be authorised.
        if link.tool.is_some() {
            return deny(
                Rule::Claim,
                "R1 authorises the app scope only; a tool is not checked here",
            );
        }
        let caller = self.caller_eq(&link.caller)?;
        self.verify_user(v, self.ctx.now, self.p, caller, &link.team, Rule::R1)?;
        self.finish(
            Rule::R1,
            &link.team,
            Some(caller),
            None,
            scopeset(caller, self.p),
            caller.dangerous,
        )
    }

    fn r3(&self, v: &Verified<TimerTick>) -> R<Out> {
        let link = self.one_link()?;
        if link.tool.is_some() {
            return deny(
                Rule::Claim,
                "R3 authorises the app scope only; a tool is not checked here",
            );
        }
        let caller = self.caller_eq(&link.caller)?;
        self.verify_timer(v, self.ctx.now, self.p, caller, &link.team, Rule::R3)?;
        self.finish(
            Rule::R3,
            &link.team,
            Some(caller),
            None,
            scopeset(caller, self.p),
            caller.dangerous,
        )
    }

    fn r2a(&self, v: &Verified<EventOrigin>) -> R<Out> {
        self.no_links()?;
        if self.p.as_str() != GATEWAY_POD {
            return deny(Rule::R2, "INGEST happens only at svc-gateway");
        }
        let ev = v.get();
        if self.req.identity.get().leaf_kid.as_ref() != Some(&ev.minter.get().kid) {
            return deny(
                Rule::R2,
                "token is not signed by the requester's own EVENT_MINT leaf",
            );
        }
        self.event_base(v, self.ctx.now)?;
        self.finish(
            Rule::R2,
            &ev.team,
            None,
            None,
            BTreeSet::from([ScopeName::Stream]),
            false,
        )
    }

    fn r2b(&self, v: &Verified<EventEntry>) -> R<Out> {
        self.no_links()?;
        let (integ, src) = self.event_entry_ok(v)?;
        if !integ.deliver_to.contains(self.p) {
            return deny(Rule::Eq5, "requester is not in deliver_to");
        }
        let mut set = BTreeSet::from([ScopeName::Stream]);
        let mut dangerous = false;
        for b in self
            .st
            .bundles
            .iter()
            .filter(|b| b.active && !b.denied && &b.pod_type == self.p)
        {
            if b.class == Class::Service && !self.st.signed_enabled(&b.id) {
                continue;
            }
            let effective_team = match b.class {
                Class::Service => None,
                Class::App => integ.team.clone(),
            };
            if self
                .event_caller(integ, src, b, &effective_team, self.p)
                .is_ok()
            {
                set.extend(scopeset(b, self.p));
                dangerous |= b.dangerous;
            }
        }
        self.finish(Rule::R2, &integ.team, None, None, set, dangerous)
    }

    fn r4_call(&self, v: &Verified<StreamEntry>, link: &Link) -> R<CallOut<'a>> {
        let entry = v.get();
        let h = &entry.header;
        if link.tool.as_ref() != Some(&entry.tool) {
            return deny(Rule::R4, "entry tool differs from the claim");
        }
        if entry.caller != link.caller {
            return deny(Rule::Eq3, "entry caller differs from the claim");
        }
        if h.team != link.team {
            return deny(Rule::Eq2, "header team differs from the claim team");
        }
        let Some(tool) = self.st.tool(&entry.tool) else {
            return deny(Rule::Eq4, "unknown tool");
        };
        if !matches!(
            tool.kind,
            ToolKind::Tenant {
                delivery: Delivery::Async,
                ..
            }
        ) {
            return deny(
                Rule::R4,
                "a stream entry needs an async, tenant-scoped tool",
            );
        }
        // AMBIGUITY-8: events are capped at 300 s and also by the tool's queue age.
        let mut max_age = tool.max_queue_age.clamp(0, QUEUE_AGE_CAP);
        if entry.origin.kind() == OriginKind::Event {
            max_age = max_age.min(EVENT_QUEUE_AGE);
        }
        let w = self.header_ok(v.proof(), h, Rule::R4, max_age, None)?;
        // AMBIGUITY-4: "W for P" is undefined; a same-pod writer belongs to R6.
        if &w == self.p {
            return deny(Rule::R4, "a same-pod writer is not a cross-pod entry (R6)");
        }
        if entry.ciphertext_digest != entry.args_digest {
            return deny(Rule::Eq8, "hash of the ciphertext differs from args_digest");
        }
        let caller = self.caller_eq(&link.caller)?;
        let facts =
            self.verify_origin(&entry.origin, h.signed_at, &w, caller, &link.team, Rule::R4)?;
        self.call_checks(
            Rule::R4,
            link,
            caller,
            &w,
            Some(facts),
            Delivery::Async,
            false,
            true,
        )
    }

    fn r4(&self, v: &Verified<StreamEntry>) -> R<Out> {
        let link = self.one_link()?;
        let out = self.r4_call(v, link)?;
        let mut set = BTreeSet::from([ScopeName::Stream]);
        set.extend(scopeset(out.tool_bundle, self.p));
        let caller = self.st.live_bundle(&link.caller.id);
        self.finish(
            Rule::R4,
            &link.team,
            caller,
            link.tool.as_ref(),
            set,
            out.dangerous,
        )
    }

    fn r5_call(&self, v: &Verified<SyncCall>, link: &Link) -> R<CallOut<'a>> {
        let call = v.get();
        let pr = call.proof.get();
        match call.proof.proof().by() {
            VerifiedBy::Chain {
                class: KeyClass::Cert,
                kid,
            } if *kid == pr.leaf.get().kid => {}
            _ => {
                return deny(
                    Rule::R5,
                    "call proof is not signed by the stapled leaf of class cert",
                );
            }
        }
        self.leaf_ok(Rule::R5, &pr.leaf, Purpose::Writer, self.ctx.now)?;
        let w = pr.leaf.get().pod_type.clone();
        if pr.caller_pod != w {
            return deny(
                Rule::R5,
                "proof caller pod type differs from the leaf cert's pod type",
            );
        }
        if pr.caller_bundle != link.caller {
            return deny(Rule::Eq3, "proof caller bundle differs from the claim");
        }
        if pr.team != link.team {
            return deny(Rule::Eq2, "proof team differs from the claim team");
        }
        // AMBIGUITY-17: a broker's asserted peer pod type must match the proof, else refuse.
        if self
            .claim
            .claimed_peer_pod
            .as_ref()
            .is_some_and(|c| *c != w)
        {
            return deny(
                Rule::R5,
                "claimed peer pod type differs from the call proof",
            );
        }
        if &pr.target_pod_type != self.p {
            return deny(
                Rule::Eq5,
                "proof target_pod_type differs from the requester",
            );
        }
        if &w == self.p {
            return deny(Rule::R5, "a same-pod peer is not a cross-pod call (R6)");
        }
        if link.tool.as_ref() != Some(&pr.tool) {
            return deny(Rule::R5, "proof tool differs from the claim");
        }
        if pr.tenant != self.claim.tenant {
            return deny(Rule::Eq1, "proof tenant differs from the request tenant");
        }
        if !valid_at(pr.iat, pr.exp, self.ctx.now, PROOF_LIFETIME) {
            return deny(Rule::Eq9, "call proof not valid now");
        }
        if self.ctx.used_nonces.contains(&pr.nonce) {
            return deny(Rule::R5, "call proof nonce already used");
        }
        if self.req.role == Role::Broker && self.req.envelope_digest != Some(pr.req_digest) {
            return deny(Rule::R5, "req_digest differs from the call envelope");
        }
        // EQ8: enforced for BOTH Role::Broker and Role::KeyService.
        match (&call.origin, pr.origin_digest, call.origin_bytes_digest) {
            (Some(_), Some(expected), Some(actual)) if actual == expected => {}
            (Some(_), _, _) => {
                return deny(
                    Rule::Eq8,
                    "hash of the origin bytes differs from proof origin_digest",
                );
            }
            (None, None, None) => {}
            (None, _, _) => {
                return deny(
                    Rule::Eq8,
                    "origin_digest must be absent when no origin is carried",
                );
            }
        }
        let Some(tool) = link.tool.as_ref().and_then(|t| self.st.tool(t)) else {
            return deny(Rule::Eq4, "unknown tool");
        };
        let caller = self.caller_eq(&link.caller)?;
        let global = tool.kind == ToolKind::Global;
        if global && self.req.role == Role::KeyService {
            return deny(
                Rule::R5,
                "Unwrap is refused for a tenant_scoped=false tool (D58)",
            );
        }
        let facts = match (&call.origin, global) {
            (Some(o), _) => {
                Some(self.verify_origin(o, self.ctx.now, &w, caller, &link.team, Rule::R5)?)
            }
            (None, true) => {
                // AMBIGUITY-13: only EQ3, EQ4, EQ6 are listed; tenant-active (EQ1) is added.
                self.tenant_eq(&pr.tenant)?;
                if caller.class == Class::App
                    && !self.st.install_active(&pr.tenant, &link.team, &caller.id)
                {
                    return deny(Rule::Eq3, "no active app-install for the caller");
                }
                None
            }
            (None, false) => return deny(Rule::R5, "a tenant-scoped tool needs an origin"),
        };
        self.call_checks(
            Rule::R5,
            link,
            caller,
            &w,
            facts,
            Delivery::Sync,
            false,
            true,
        )
    }

    fn r5(&self, v: &Verified<SyncCall>) -> R<Out> {
        let link = self.one_link()?;
        let out = self.r5_call(v, link)?;
        let set = call_scopeset(&out, self.p);
        let caller = self.st.live_bundle(&link.caller.id);
        self.finish(
            Rule::R5,
            &link.team,
            caller,
            link.tool.as_ref(),
            set,
            out.dangerous,
        )
    }

    fn r6(&self, a: &Authority) -> R<Out> {
        let links = &self.claim.links;
        if links.len() > 2 {
            return deny(Rule::Eq10, "chain depth is at most 2");
        }
        match (a, links.as_slice()) {
            (Authority::Direct(d), [link]) => {
                let caller = self.caller_eq(&link.caller)?;
                let facts = self.direct_facts(d, caller, &link.team)?;
                let out = self.call_checks(
                    Rule::R6,
                    link,
                    caller,
                    self.p,
                    Some(facts),
                    Delivery::Sync,
                    false,
                    false,
                )?;
                let set = call_scopeset(&out, self.p);
                self.finish(
                    Rule::R6,
                    &link.team,
                    Some(caller),
                    link.tool.as_ref(),
                    set,
                    out.dangerous,
                )
            }
            // AMBIGUITY-15 (resolved, round 7): hop 2 follows any first hop R1 to R5.
            (_, [first, second]) => {
                let out1 = match a {
                    Authority::Entry(e) => self.r4_call(e, first)?,
                    Authority::Call(c) => self.r5_call(c, first)?,
                    Authority::Direct(d) => {
                        let caller = self.caller_eq(&first.caller)?;
                        let facts = self.direct_facts(d, caller, &first.team)?;
                        self.call_checks(
                            Rule::R6,
                            first,
                            caller,
                            self.p,
                            Some(facts),
                            Delivery::Sync,
                            false,
                            false,
                        )?
                    }
                };
                if out1.facts.is_none() {
                    return deny(Rule::R6, "hop 2 needs an origin-rooted first hop");
                }
                let s = self.caller_eq(&second.caller)?;
                if s.id != out1.tool_bundle.id {
                    return deny(
                        Rule::Eq3,
                        "hop-2 caller is not the bundle that hosts the first tool",
                    );
                }
                if second.team.is_some() {
                    return deny(
                        Rule::Eq2,
                        "hop 2 runs under the global service grant (empty team)",
                    );
                }
                let out2 = self.call_checks(
                    Rule::R6,
                    second,
                    s,
                    self.p,
                    out1.facts,
                    Delivery::Sync,
                    true,
                    false,
                )?;
                if self
                    .st
                    .grants
                    .iter()
                    .any(|g| g.active && g.caller == out2.tool_bundle.id)
                {
                    return deny(Rule::Eq10, "the hop-2 leaf holds tool-call grants");
                }
                let set = call_scopeset(&out2, self.p);
                self.finish(
                    Rule::R6,
                    &second.team,
                    Some(s),
                    second.tool.as_ref(),
                    set,
                    out1.dangerous || out2.dangerous,
                )
            }
            (_, _) => deny(Rule::R6, "hop 2 needs exactly two claim links"),
        }
    }

    fn row_scope_checks(&self, row: Rule, scopes: &BTreeSet<ScopeName>) -> R<()> {
        // AMBIGUITY-10: EQ7 is not cited for R7 and R8, but "requester entitlement" is.
        if !scopes.contains(&self.claim.scope) {
            return deny(Rule::Eq7, "requested scope is not one of the row's scopes");
        }
        self.entitled(&self.claim.tenant, &self.claim.scope, row)
    }

    fn row_result(&self, row: Rule, scopes: &BTreeSet<ScopeName>) -> Out {
        Out {
            scope: Scope {
                row,
                tenant: self.claim.tenant.clone(),
                team: None,
                caller: None,
                tool: None,
                scopes: scopes.clone(),
                granted: self.claim.scope.clone(),
            },
            dangerous: false,
            gate: Gate::Fresh,
        }
    }

    fn r7(&self, id: &JobId, purpose: JobKind) -> R<Out> {
        self.no_links()?;
        let Some(j) = self.st.jobs.iter().find(|j| &j.id == id) else {
            return deny(Rule::R7, "no such job row");
        };
        if j.tenant != self.claim.tenant {
            return deny(Rule::Eq1, "job tenant differs from the request tenant");
        }
        if j.status != RowStatus::Active {
            return deny(Rule::R7, "job row is cancelled");
        }
        if j.epoch != self.st.head_epoch {
            return deny(Rule::R7, "job row epoch differs from the head's");
        }
        if self.ctx.now < j.not_before || self.ctx.now > j.not_after {
            return deny(Rule::R7, "now is outside not_before..not_after");
        }
        if j.kind != purpose {
            return deny(Rule::R7, "job kind differs from the requested purpose");
        }
        if j.kind == JobKind::RotateKek && self.p.as_str() != OPERATOR_POD {
            return deny(
                Rule::R7,
                "RotateKek jobs may only run on the operator pod type",
            );
        }
        self.row_scope_checks(Rule::R7, &j.scopes)?;
        Ok(self.row_result(Rule::R7, &j.scopes))
    }

    fn r8(&self, id: &JobId, first_seen: &Verified<Secs>) -> R<Out> {
        self.no_links()?;
        if first_seen.proof().by() != &VerifiedBy::KeyServiceMac {
            return deny(
                Rule::R8,
                "first_seen_at must be a key-service MAC-checked value",
            );
        }
        let Some(e) = self.st.erasures.iter().find(|e| &e.id == id) else {
            return deny(Rule::R8, "no such erase-scheduled row");
        };
        if e.tenant != self.claim.tenant {
            return deny(Rule::Eq1, "erase tenant differs from the request tenant");
        }
        if e.status != RowStatus::Active {
            return deny(Rule::R8, "erase row is cancelled");
        }
        if e.epoch != self.st.head_epoch {
            return deny(Rule::R8, "erase row epoch differs from the head's");
        }
        let Some(cancel_end) = first_seen.get().checked_add(self.st.erase_cancel_window) else {
            return deny(Rule::R8, "erase cancel window overflow");
        };
        let start = e.not_before.max(cancel_end);
        if self.ctx.now < start || self.ctx.now > e.not_after {
            return deny(
                Rule::R8,
                "now is outside max(not_before, first_seen_at + cancel window)..not_after",
            );
        }
        self.row_scope_checks(Rule::R8, &e.scopes)?;
        Ok(self.row_result(Rule::R8, &e.scopes))
    }

    fn r9(&self, v: &Verified<HookRecord>) -> R<Out> {
        self.no_links()?;
        if v.proof().by() != &VerifiedBy::InPodSocket {
            return deny(
                Rule::R9,
                "a hook record must arrive over the authenticated in-pod socket",
            );
        }
        let t = &v.get().tenant;
        // AMBIGUITY-11: R9 cites no EQ; tenant-active (EQ1) is applied anyway.
        self.tenant_eq(t)?;
        let sc = &self.claim.scope;
        let flagged = self.st.entitlements.iter().any(|en| {
            &en.pod_type == self.p
                && &en.tenant == t
                && !en.suspended
                && en.hook_scopes.contains(sc)
                && en.scopes.contains(sc)
        });
        if !flagged {
            return deny(Rule::R9, "entitlement carries no hook flag for the scope");
        }
        let set = BTreeSet::from([sc.clone()]);
        Ok(Out {
            scope: self.row_result(Rule::R9, &set).scope,
            dangerous: false,
            gate: Gate::None,
        })
    }
}
