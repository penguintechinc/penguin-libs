//! Negative (and boundary) tests covering every Critical and High security audit fix.
#![allow(clippy::unwrap_used, clippy::expect_used)]

mod common;

use common::Expect::{Deny as No, Ok as Yes};
use common::*;
use rstest::rstest;
use rust_dataplane_authorise::approval::*;
use rust_dataplane_authorise::deny::Rule::{self, *};
use rust_dataplane_authorise::evidence::Role;
use rust_dataplane_authorise::ids::{JobId, ScheduleId, ScopeName};
use rust_dataplane_authorise::state::*;
use rust_dataplane_authorise::verified::{KeyClass, Proof};

fn tw(f: fn(&mut Fx)) -> fn(&mut Fx) {
    f
}

fn run(w: Which, tweak: fn(&mut Fx), want: Expect) {
    let mut fx = Fx::new(w);
    tweak(&mut fx);
    check(fx.run(), want);
}

#[rstest]
// Fix 1: CallProof origin_digest, caller_bundle, team + EQ8 for BOTH Broker and KeyService.
#[case::fix1_r5_broker_origin_digest_mismatch(Which::R5, tw(|f| f.sync_origin_bytes_digest = Some(d(51))), No(Eq8, "proof origin_digest"))]
#[case::fix1_r5_key_service_origin_digest_mismatch(Which::R5, tw(|f| { f.role = Role::KeyService; f.sync_origin_bytes_digest = Some(d(51)); }), No(Eq8, "proof origin_digest"))]
#[case::fix1_r6_hop2_call_key_service_origin_digest_mismatch(Which::R6Hop2Call, tw(|f| { f.role = Role::KeyService; f.sync_origin_bytes_digest = Some(d(51)); }), No(Eq8, "proof origin_digest"))]
#[case::fix1_r5_proof_caller_bundle_mismatch(Which::R5, tw(|f| f.proof.caller_bundle.id = bundle("loc-b")), No(Eq3, "proof caller bundle"))]
#[case::fix1_r5_proof_team_mismatch(Which::R5, tw(|f| f.proof.team = team("team-b")), No(Eq2, "proof team"))]
#[case::fix1_r5_global_unexpected_origin_digest(Which::R5Global, tw(|f| f.proof.origin_digest = Some(d(50))), No(Eq8, "origin_digest must be absent"))]
// Fix 2: Outer entry signature check in header_ok (EventEntry & StreamEntry) + requester/state proof variants.
#[case::fix2_r2b_outer_proof_wrong_kid(Which::R2b, tw(|f| f.entry_proof_kid = Some("other-leaf")), No(R2, "not signed by its writer leaf"))]
#[case::fix2_r2b_outer_proof_wrong_class(Which::R2b, tw(|f| f.entry_proof_class = KeyClass::Sts), No(R2, "not signed by its writer leaf"))]
#[case::fix2_r4_outer_proof_wrong_kid(Which::R4, tw(|f| f.entry_proof_kid = Some("other-leaf")), No(R4, "not signed by its writer leaf"))]
#[case::fix2_r6_event_entry_outer_proof_wrong_kid(Which::R6Wide, tw(|f| f.entry_proof_kid = Some("other-leaf")), No(R2, "not signed by its writer leaf"))]
#[case::fix2_r6_stream_entry_outer_proof_wrong_kid(Which::R6Hop2Entry, tw(|f| f.entry_proof_kid = Some("other-leaf")), No(R4, "not signed by its writer leaf"))]
#[case::fix2_requester_identity_wrong_proof(Which::R1, tw(|f| f.req_identity_proof = Proof::state_row()), No(Claim, "peer_identity"))]
#[case::fix2_state_wrong_proof(Which::R1, tw(|f| f.state_proof = Proof::peer_identity()), No(Claim, "state row"))]
// Fix 4: r6 refuses KeyService for global tools, strips Stream/Cache for global tools, enforces Delivery::Sync.
#[case::fix4_r6_global_tool_refused_for_key_service(Which::R6Direct, tw(|f| { f.role = Role::KeyService; f.tool_mut("tool-local").kind = ToolKind::Global; }), No(R6, "Unwrap is refused"))]
#[case::fix4_r6_global_tool_strips_cache_store(Which::R6Direct, tw(|f| { f.tool_mut("tool-local").kind = ToolKind::Global; f.bundle_mut("loc-b").stores.insert(Store::Cache); f.claim.scope = ScopeName::Cache; }), No(Eq7, "not in the authorised set"))]
#[case::fix4_r6_rejects_async_tool_direct(Which::R6Direct, tw(|f| { f.tool_mut("tool-local").kind = ToolKind::Tenant { delivery: Delivery::Async, writes: false }; }), No(R6, "delivery mode"))]
#[case::fix4_r6_rejects_async_tool_hop2(Which::R6Hop2Call, tw(|f| { f.tool_mut("tool-l").kind = ToolKind::Tenant { delivery: Delivery::Async, writes: false }; }), No(R6, "delivery mode"))]
// Fix 5: signed_enabled(&b.id) enforced for service-class bundles in r2b, callers in r4/r5/r6, and global r5.
#[case::fix5_r2b_disabled_service_bundle_excluded(Which::R2bWide, tw(|f| { f.st.enablement.insert(bundle("gw-sub"), false); }), No(Eq7, "not in the authorised set"))]
#[case::fix5_r4_disabled_service_caller_denied(Which::R4Event, tw(|f| { service_rooted(f, "tool-x", "x:call"); f.st.enablement.insert(bundle("gw-sub"), false); }), No(Eq4, "caller service bundle"))]
#[case::fix5_r5_disabled_service_caller_denied(Which::R5Event, tw(|f| { service_rooted(f, "tool-y", "y:call"); f.st.enablement.insert(bundle("gw-sub"), false); }), No(Eq4, "caller service bundle"))]
#[case::fix5_r6_disabled_service_caller_denied(Which::R6Wide, tw(|f| { f.st.enablement.insert(bundle("gw-sub"), false); }), No(Eq4, "caller service bundle"))]
#[case::fix5_r5_global_disabled_service_caller_denied(Which::R5Global, tw(|f| { f.bundle_mut("app-a").class = Class::Service; f.st.enablement.insert(bundle("app-a"), false); }), No(Eq4, "caller service bundle"))]
// Fix 6: EventEntry args_digest + ciphertext_digest EQ8 check.
#[case::fix6_r2b_event_entry_ciphertext_mismatch(Which::R2b, tw(|f| f.ct_digest = d(61)), No(Eq8, "ciphertext"))]
#[case::fix6_r6_event_entry_ciphertext_mismatch(Which::R6Wide, tw(|f| f.ct_digest = d(61)), No(Eq8, "ciphertext"))]
// Fix 7: Freshness::Blind and Withheld enforce D45 1h head_age cap even when read_age is small.
#[case::fix7_blind_head_age_past_quiet_bound_denied(Which::R1, tw(|f| f.freshness = Freshness::Blind { read_age: 10, head_age: 3601 }), No(Freshness, "freshness bound"))]
#[case::fix7_withheld_head_age_past_quiet_bound_denied(Which::R1, tw(|f| f.freshness = Freshness::Withheld { read_age: 10, head_age: 3601 }), No(Freshness, "freshness bound"))]
#[case::fix7_blind_negative_head_age_denied(Which::R1, tw(|f| f.freshness = Freshness::Blind { read_age: 10, head_age: -1 }), No(Freshness, "freshness bound"))]
// Fix 8: Checked arithmetic fails closed on i64 overflow.
#[case::fix8_valid_at_overflow_fails_closed(Which::R1, tw(|f| { f.user.iat = i64::MIN; f.user.exp = i64::MAX; }), No(Eq9, "user origin"))]
#[case::fix8_leaf_not_after_overflow_fails_closed(Which::R4, tw(|f| f.writer.not_after = i64::MAX), No(R4, "time overflow"))]
#[case::fix8_header_signed_at_overflow_fails_closed(Which::R4, tw(|f| { f.now = i64::MAX; f.hdr_signed_at = i64::MAX; }), No(Eq9, "time overflow"))]
#[case::fix8_r8_cancel_window_overflow_fails_closed(Which::R8, tw(|f| { f.first_seen = i64::MAX; }), No(R8, "overflow"))]
#[case::fix8_timer_retention_overflow_fails_closed(Which::R3, tw(|f| { f.st.windows[0].valid_until = i64::MAX; }), No(Eq9, "overflow"))]
// Fix 9: verify_timer multi-window, event_caller service team.is_none(), r7 RotateKek, verify_user denied_kids, event_id, GrantRow.expires_at.
#[case::fix9_timer_skips_retired_window_and_matches_active_window(Which::R3, tw(|f| {
    let mut old = f.st.windows[0].clone();
    old.retired = true;
    old.valid_from = 0;
    old.valid_until = 50_000;
    f.st.windows.insert(0, old);
}), Yes)]
#[case::fix9_timer_matches_second_active_window(Which::R3, tw(|f| {
    let mut earlier = f.st.windows[0].clone();
    earlier.valid_from = 90_000;
    earlier.valid_until = 95_000;
    f.st.windows.insert(0, earlier);
}), Yes)]
#[case::fix9_service_event_caller_non_empty_team_denied(Which::R5Event, tw(|f| {
    service_rooted(f, "tool-y", "y:call");
    f.event.src = src("src-hook");
    f.event.team = team("team-a");
    f.hdr_team = team("team-a");
    f.st.sources[1].class = Class::Service;
    f.st.subscriptions.push(Subscription {
        tenant: TenantSel::One(tenant("t1")),
        bundle: bundle("gw-sub"),
        src: src("src-hook"),
        class: Class::Service,
        active: true,
    });
    f.claim.links[0].team = team("team-a");
    f.proof.team = team("team-a");
}), No(Eq2, "link team differs"))]
#[case::fix9_r7_rotate_kek_refused_for_non_operator(Which::R7, tw(|f| {
    f.st.jobs[0].kind = JobKind::RotateKek;
    f.job_purpose = JobKind::RotateKek;
}), No(R7, "operator"))]
#[case::fix9_r7_rotate_kek_allowed_for_operator(Which::R7, tw(|f| {
    f.p = "operator";
    f.st.jobs[0].kind = JobKind::RotateKek;
    f.job_purpose = JobKind::RotateKek;
    f.st.entitlements.push(Entitlement {
        pod_type: pod("operator"),
        tenant: tenant("t1"),
        scopes: [sc_b("app-a")].into_iter().collect(),
        hook_scopes: Default::default(),
        suspended: false,
    });
}), Yes)]
#[case::fix9_verify_user_denied_kid(Which::R1, tw(|f| { f.st.denied_kids.insert(kid("sts-1")); }), No(R1, "denied"))]
#[case::fix9_event_id_empty_denied(Which::R2a, tw(|f| f.event.event_id = String::new()), No(R2, "event_id"))]
#[case::fix9_event_id_whitespace_denied(Which::R2a, tw(|f| f.event.event_id = "ev 1".into()), No(R2, "event_id"))]
#[case::fix9_grant_expired_denied(Which::R5, tw(|f| f.st.grants[1].expires_at = Some(NOW - 1)), No(Eq6, "no active tool.call grant"))]
#[case::fix9_grant_unexpired_accepted(Which::R5, tw(|f| f.st.grants[1].expires_at = Some(NOW)), Yes)]
fn security_hardening_cases(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[test]
fn fix3_add_second_admin_cannot_overwrite_d60_cross_tenant() {
    let c = Case {
        class: OpClass::A2,
        row: RowScope::Tenant(tenant("t1")),
        approver: Approver::SystemAdmin,
        system_qualified: 2,
        tenant_qualified: 1,
        cross_tenant_switch_on: true,
        relaxable: Relaxable::AddSecondAdmin,
        system_relaxed_after: None,
        tenant_relaxed_after: Some(900),
        now: 1000,
    };
    assert_eq!(
        approvers_needed(&c),
        Ok(Need {
            approvers: 2,
            system_admins_only: true
        })
    );
}

#[test]
fn fix3_separate_system_and_tenant_cooling_off_markers() {
    // Tenant roster is still cooling off, but system roster has cooled off:
    // tenant admin AddSecondAdmin must NOT relax using system_relaxed_after.
    let c = Case {
        class: OpClass::A2,
        row: RowScope::Tenant(tenant("t1")),
        approver: Approver::TenantAdmin(tenant("t1")),
        system_qualified: 2,
        tenant_qualified: 1,
        cross_tenant_switch_on: true,
        relaxable: Relaxable::AddSecondAdmin,
        system_relaxed_after: Some(900),
        tenant_relaxed_after: Some(2000),
        now: 1000,
    };
    assert_eq!(
        approvers_needed(&c),
        Ok(Need {
            approvers: 2,
            system_admins_only: true
        })
    );
}

#[test]
fn fix3_d60_cross_tenant_a2_cooling_off_enforced() {
    let c = Case {
        class: OpClass::A2,
        row: RowScope::Tenant(tenant("t1")),
        approver: Approver::SystemAdmin,
        system_qualified: 1,
        tenant_qualified: 3,
        cross_tenant_switch_on: true,
        relaxable: Relaxable::No,
        system_relaxed_after: Some(2000),
        tenant_relaxed_after: None,
        now: 1000,
    };
    assert_eq!(approvers_needed(&c).unwrap_err().rule, Rule::Approval);
}

#[test]
fn fix8_approval_pool_overflow_fails_closed() {
    let c = Case {
        class: OpClass::A1,
        row: RowScope::Tenant(tenant("t1")),
        approver: Approver::TenantAdmin(tenant("t1")),
        system_qualified: u32::MAX,
        tenant_qualified: 1,
        cross_tenant_switch_on: true,
        relaxable: Relaxable::No,
        system_relaxed_after: None,
        tenant_relaxed_after: None,
        now: 1000,
    };
    assert_eq!(approvers_needed(&c).unwrap_err().rule, Rule::Approval);
}

#[test]
fn fix8_cadence_overflow_fails_closed() {
    let interval = Cadence::Interval {
        anchor: i64::MIN,
        interval_s: 60,
    };
    assert!(!interval.is_tick(i64::MAX));
    let cron = Cadence::Cron(CronSpec::default());
    assert!(!cron.is_tick(i64::MAX - (i64::MAX % 60)));
    // Keep unused imports check quiet if ScheduleId/JobId are used here
    let _ = (ScheduleId::new("sch-x").unwrap(), JobId::new("job-x").unwrap());
}
