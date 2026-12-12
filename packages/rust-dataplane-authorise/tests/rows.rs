//! One accept and at least one deny per row R1 to R9 of annex 4.2. Every deny
//! asserts the rule AND a reason substring, so a deny for the wrong cause fails.
#![allow(clippy::unwrap_used, clippy::expect_used)]
mod common;
use rust_dataplane_rust_dataplane_authorise::deny::Rule::*;
use rust_dataplane_rust_dataplane_authorise::evidence::{Purpose, Role};
use rust_dataplane_rust_dataplane_authorise::state::*;
use rust_dataplane_rust_dataplane_authorise::verified::{KeyClass, Proof};
use common::Expect::{Deny as No, Ok as Yes};
use common::*;
use rstest::rstest;

/// Pins a closure to the tweak signature so rstest case expressions infer.
fn tw(f: fn(&mut Fx)) -> fn(&mut Fx) {
    f
}

fn run(w: Which, tweak: fn(&mut Fx), want: Expect) {
    let mut fx = Fx::new(w);
    tweak(&mut fx);
    check(fx.run(), want);
}

#[rstest]
#[case::accept_app_scope_with_store(tw(|_| {}), Yes)]
#[case::deny_token_not_sts_class(tw(|f| f.user_class = KeyClass::Fallback), No(R1, "sts key class"))]
#[case::deny_no_app_install(tw(|f| f.st.installs.clear()), No(R1, "app-install"))]
#[case::deny_app_src_not_a_source_row(tw(|f| f.user.src = src("src-nope")), No(R1, "source row"))]
#[case::deny_requester_does_not_host_app(tw(|f| f.p = "svc-b"), No(Eq5, "does not host the origin app"))]
#[case::deny_tool_in_r1_link(tw(|f| f.claim.links[0].tool = Some(tool("tool-x"))), No(Claim, "app scope only"))]
#[case::deny_requested_scope_outside_scopeset(tw(|f| f.claim.scope = sc_b("tool-b")), No(Eq7, "not in the authorised set"))]
#[case::deny_two_links(tw(|f| f.claim.links.push(f.claim.links[0].clone())), No(Eq10, "depth"))]
fn r1_user_origin_direct(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R1, t, want);
}

#[rstest]
#[case::accept_gateway_ingest_stream(tw(|_| {}), Yes)]
#[case::deny_not_at_gateway(tw(|f| f.p = "svc-a"), No(R2, "only at svc-gateway"))]
#[case::deny_not_requesters_own_leaf(tw(|f| f.leaf_kid = Some("other-leaf")), No(R2, "own EVENT_MINT"))]
#[case::deny_minter_without_event_mint(tw(|f| f.event_minter = leaf_raw("gw-leaf", "svc-gateway", &[Purpose::Writer])), No(R2, "required purpose"))]
#[case::deny_minter_not_on_gateway(tw(|f| f.event_minter = leaf_raw("gw-leaf", "svc-a", &[Purpose::EventMint])), No(R2, "not on svc-gateway"))]
#[case::deny_minter_kid_denied(tw(|f| { f.st.denied_kids.insert(kid("gw-leaf")); }), No(R2, "denied"))]
#[case::deny_token_signed_by_other_key(tw(|f| f.event_proof_kid = Some("someone-else")), No(R2, "not signed by its minter leaf"))]
#[case::deny_token_wrong_class(tw(|f| f.event_proof_class = KeyClass::Sts), No(R2, "not signed by its minter leaf"))]
#[case::deny_no_active_integration(tw(|f| f.st.integrations[0].active = false), No(R2, "no active integration"))]
#[case::deny_scope_beyond_stream(tw(|f| f.claim.scope = sc_b("app-a")), No(Eq7, "not in the authorised set"))]
fn r2a_event_ingest(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R2a, t, want);
}

#[rstest]
#[case::accept_stream_and_subscriber_scope(tw(|_| {}), Yes)]
#[case::accept_stream_scope_itself(tw(|f| f.claim.scope = rust_dataplane_authorise::ids::ScopeName::Stream), Yes)]
#[case::deny_writer_without_writer_purpose(tw(|f| f.writer = leaf_raw("gw-leaf", "svc-gateway", &[Purpose::EventMint])), No(R2, "required purpose"))]
#[case::deny_writer_not_gateway(tw(|f| f.writer = leaf_raw("gw-leaf", "svc-a", &[Purpose::Writer, Purpose::EventMint])), No(R2, "writer is not on the pod type"))]
#[case::deny_requester_not_in_deliver_to(tw(|f| f.st.integrations[0].deliver_to.clear()), No(Eq5, "deliver_to"))]
#[case::deny_origin_expired_at_signed_at(tw(|f| f.event.exp = f.hdr_signed_at - 100), No(Eq9, "event origin"))]
#[case::deny_origin_digest_mismatch(tw(|f| f.origin_bytes_digest = d(51)), No(Eq8, "origin_digest"))]
#[case::deny_header_team_not_integration_team(tw(|f| f.hdr_team = team("team-b")), No(Eq2, "header team"))]
#[case::deny_subscriber_scope_not_subscribed(tw(|f| f.st.subscriptions.clear()), No(Eq7, "not in the authorised set"))]
fn r2b_event_entry(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R2b, t, want);
}

#[rstest]
#[case::accept_service_subscriber_on_tenant_wide(tw(|_| {}), Yes)]
#[case::deny_app_class_not_admitted_on_tenant_wide(tw(|f| f.claim.scope = sc_b("app-a")), No(Eq7, "not in the authorised set"))]
fn r2b_tenant_wide(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R2bWide, t, want);
}

#[rstest]
#[case::deny_bare_token_alone_gives_no_scope(tw(|_| {}), No(R2, "origin only"))]
fn r2c_bare_event_token_alone(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::Bare, t, want);
}

#[rstest]
#[case::accept_app_scope_for_a_tick(tw(|_| {}), Yes)]
#[case::deny_window_retired(tw(|f| f.st.windows[0].retired = true), No(R3, "retired"))]
#[case::deny_tick_off_cadence(tw(|f| f.tick.tick = 99_961), No(R3, "cadence"))]
#[case::deny_tick_after_valid_until(tw(|f| f.st.windows[0].valid_until = 99_900), No(R3, "cadence"))]
// AMBIGUITY-6 (round 6): cadence anchors at the schedule's own anchor or cron, not valid_from.
#[case::accept_tick_on_anchor_though_off_valid_from(tw(|f| f.st.windows[0].valid_from = 99_001), Yes)]
#[case::deny_tick_on_valid_from_but_off_anchor(tw(|f| { f.st.windows[0].valid_from = 99_960; f.st.windows[0].cadence = Cadence::Interval { anchor: 99_961, interval_s: 60 }; }), No(R3, "cadence"))]
#[case::accept_tick_before_anchor_on_the_grid(tw(|f| f.st.windows[0].cadence = Cadence::Interval { anchor: 100_020, interval_s: 60 }), Yes)]
#[case::deny_zero_interval(tw(|f| f.st.windows[0].cadence = Cadence::Interval { anchor: 99_960, interval_s: 0 }), No(R3, "cadence"))]
#[case::accept_cron_matching_tick(tw(|f| f.st.windows[0].cadence = Cadence::Cron(CronSpec { minute: vec![46], hour: vec![3], dow: vec![5], ..Default::default() })), Yes)]
#[case::deny_cron_wrong_minute(tw(|f| f.st.windows[0].cadence = Cadence::Cron(CronSpec { minute: vec![47], ..Default::default() })), No(R3, "cadence"))]
#[case::deny_cron_wrong_day_of_week(tw(|f| f.st.windows[0].cadence = Cadence::Cron(CronSpec { dow: vec![4], ..Default::default() })), No(R3, "cadence"))]
#[case::deny_cron_wrong_month(tw(|f| f.st.windows[0].cadence = Cadence::Cron(CronSpec { month: vec![2], ..Default::default() })), No(R3, "cadence"))]
#[case::accept_cron_day_and_month(tw(|f| f.st.windows[0].cadence = Cadence::Cron(CronSpec { dom: vec![2], month: vec![1], ..Default::default() })), Yes)]
#[case::deny_no_window_for_schedule(tw(|f| f.st.windows.clear()), No(R3, "no window"))]
#[case::deny_window_on_other_pod_type(tw(|f| f.st.windows[0].pod_type = pod("svc-b")), No(Eq5, "window pod type"))]
#[case::deny_schedule_app_is_not_caller(tw(|f| f.st.schedules[0].app = bundle("loc-b")), No(Eq3, "schedule app"))]
#[case::deny_no_app_install(tw(|f| f.st.installs.clear()), No(R3, "app-install"))]
#[case::deny_tick_too_old(tw(|f| f.now = 99_960 + 66), No(Eq9, "tick not usable"))]
#[case::accept_tick_within_grace_and_skew(tw(|f| f.now = 99_960 + 65), Yes)]
#[case::deny_tool_in_r3_link(tw(|f| f.claim.links[0].tool = Some(tool("tool-x"))), No(Claim, "app scope only"))]
fn r3_timer(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R3, t, want);
}

#[rstest]
#[case::accept_user_origin(Which::R4, tw(|_| {}), Yes)]
#[case::accept_event_origin_r2c(Which::R4Event, tw(|_| {}), Yes)]
#[case::accept_timer_origin(Which::R4Timer, tw(|_| {}), Yes)]
#[case::deny_writer_is_ca(Which::R4, tw(|f| f.writer.ca = true), No(R4, "CA cert"))]
#[case::deny_writer_kid_denied(Which::R4, tw(|f| { f.st.denied_kids.insert(kid("a-leaf")); }), No(R4, "denied"))]
#[case::deny_writer_cert_expired_at_signed_at(Which::R4, tw(|f| f.writer.not_after = NOW - 100), No(R4, "not valid"))]
#[case::deny_writer_without_writer_purpose(Which::R4, tw(|f| f.writer.purposes.clear()), No(R4, "required purpose"))]
#[case::deny_target_pod_not_requester(Which::R4, tw(|f| f.hdr_target = pod("svc-a")), No(Eq5, "target_pod_type"))]
#[case::deny_same_pod_writer(Which::R4, tw(|f| { f.p = "svc-a"; f.hdr_target = pod("svc-a"); }), No(R4, "same-pod writer"))]
#[case::deny_sync_tool_in_entry(Which::R4, tw(|f| { f.entry_tool = tool("tool-y"); f.claim.links[0].tool = Some(tool("tool-y")); }), No(R4, "async"))]
#[case::deny_entry_tool_not_claimed_tool(Which::R4, tw(|f| f.entry_tool = tool("tool-y")), No(R4, "entry tool"))]
#[case::deny_ciphertext_digest(Which::R4, tw(|f| f.ct_digest = d(61)), No(Eq8, "ciphertext"))]
#[case::deny_entry_too_old(Which::R4, tw(|f| f.hdr_signed_at = NOW - 301), No(Eq9, "entry age"))]
#[case::deny_entry_from_the_future(Which::R4, tw(|f| f.hdr_signed_at = NOW + 6), No(Eq9, "entry age"))]
#[case::deny_origin_not_valid_at_signed_at(Which::R4, tw(|f| f.user.iat = NOW - 4), No(Eq9, "user origin"))]
#[case::deny_scope_is_stream_plus_tool_bundle_only(Which::R4, tw(|f| f.claim.scope = sc_b("app-a")), No(Eq7, "not in the authorised set"))]
fn r4_stream_entry(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_user_origin(Which::R5, tw(|_| {}), Yes)]
#[case::accept_event_origin_r2c(Which::R5Event, tw(|_| {}), Yes)]
#[case::accept_global_tool_no_origin_at_broker(Which::R5Global, tw(|_| {}), Yes)]
#[case::deny_proof_expired(Which::R5, tw(|f| f.proof.exp = NOW - 6), No(Eq9, "call proof"))]
#[case::deny_proof_lifetime_over_60s(Which::R5, tw(|f| f.proof.exp = NOW + 100), No(Eq9, "call proof"))]
#[case::deny_nonce_already_used(Which::R5, tw(|f| { f.used_nonces.insert(jti("n-1")); }), No(R5, "nonce"))]
#[case::deny_req_digest_mismatch_at_broker(Which::R5, tw(|f| f.envelope = d(91)), No(R5, "req_digest"))]
#[case::accept_key_service_cannot_see_envelope(Which::R5, tw(|f| { f.role = Role::KeyService; f.envelope = d(91); }), Yes)]
#[case::deny_proof_target_not_requester(Which::R5, tw(|f| f.proof.target_pod_type = pod("svc-a")), No(Eq5, "target_pod_type"))]
#[case::deny_proof_not_signed_by_cert_class(Which::R5, tw(|f| f.proof_class = KeyClass::Sts), No(R5, "stapled leaf"))]
#[case::deny_leaf_without_writer(Which::R5, tw(|f| f.proof.leaf = leaf_v("a-leaf", "svc-a", &[Purpose::EventMint])), No(R5, "required purpose"))]
#[case::deny_same_pod_peer(Which::R5, tw(|f| { f.proof.leaf = leaf_v("a-leaf", "svc-b", &[Purpose::Writer]); f.proof.caller_pod = pod("svc-b"); }), No(R5, "same-pod"))]
#[case::deny_proof_caller_pod_not_leaf_pod(Which::R5, tw(|f| f.proof.caller_pod = pod("svc-gateway")), No(R5, "caller pod type"))]
#[case::deny_proof_tool_not_claimed_tool(Which::R5, tw(|f| f.proof.tool = tool("tool-x")), No(R5, "proof tool"))]
#[case::deny_proof_tenant_not_request_tenant(Which::R5, tw(|f| f.proof.tenant = tenant("t2")), No(Eq1, "proof tenant"))]
#[case::deny_async_tool_over_sync_call(Which::R5, tw(|f| { f.proof.tool = tool("tool-x"); f.claim.links[0].tool = Some(tool("tool-x")); }), No(R5, "delivery mode"))]
#[case::deny_tenant_tool_without_origin(Which::R5, tw(|f| { f.origin_sel = OriginSel::None; f.proof.origin_digest = None; f.sync_origin_bytes_digest = None; }), No(R5, "needs an origin"))]
#[case::deny_global_tool_for_key_service_unwrap(Which::R5Global, tw(|f| f.role = Role::KeyService), No(R5, "Unwrap is refused"))]
#[case::deny_global_tool_caller_without_install(Which::R5Global, tw(|f| f.st.installs.clear()), No(Eq3, "app-install"))]
fn r5_sync_call(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_same_pod_call_after_direct_origin(Which::R6Direct, tw(|_| {}), Yes)]
#[case::accept_same_pod_service_rooted_pii(Which::R6Wide, tw(|_| {}), Yes)]
#[case::accept_hop2_over_stream_entry(Which::R6Hop2Entry, tw(|_| {}), Yes)]
#[case::accept_hop2_over_sync_call(Which::R6Hop2Call, tw(|_| {}), Yes)]
#[case::deny_tool_not_hosted_on_p(Which::R6Direct, tw(|f| f.bundle_mut("loc-b").pod_type = pod("svc-b")), No(Eq4, "does not host the tool"))]
#[case::deny_direct_origin_with_two_links_wrong_hop2_caller(Which::R6Direct, tw(|f| f.claim.links.push(f.claim.links[0].clone())), No(Eq3, "hop-2 caller"))]
#[case::deny_hop2_with_one_link(Which::R6Hop2Call, tw(|f| { f.claim.links.pop(); }), No(R6, "exactly two"))]
#[case::deny_three_links(Which::R6Hop2Call, tw(|f| f.claim.links.push(f.claim.links[1].clone())), No(Eq10, "depth"))]
#[case::deny_hop2_caller_not_first_tool_bundle(Which::R6Hop2Call, tw(|f| f.claim.links[1].caller = rust_dataplane_authorise::evidence::CallerRef { id: bundle("loc-b"), digest: d(6) }), No(Eq3, "hop-2 caller"))]
#[case::deny_hop2_non_empty_team(Which::R6Hop2Call, tw(|f| f.claim.links[1].team = team("team-a")), No(Eq2, "empty team"))]
#[case::deny_hop2_leaf_holds_grants(Which::R6Hop2Call, tw(|f| f.st.grants.push(f.st.grants[0].clone().with_caller("svc-l", 5))), No(Eq10, "hop-2 leaf"))]
#[case::deny_hop2_needs_global_grant_not_tenant_grant(Which::R6Hop2Call, tw(|f| { let g = f.st.grants.iter_mut().find(|g| g.caller.as_str() == "svc-s").unwrap(); g.tenant = TenantSel::One(tenant("t1")); }), No(Eq6, "no active tool.call grant"))]
#[case::deny_hop2_first_hop_forged_proof(Which::R6Hop2Call, tw(|f| f.proof_class = KeyClass::Sts), No(R5, "stapled leaf"))]
fn r6_same_pod_and_hop2(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_export_job(tw(|_| {}), Yes)]
#[case::deny_job_cancelled(tw(|f| f.st.jobs[0].status = RowStatus::Cancelled), No(R7, "cancelled"))]
#[case::deny_job_from_old_epoch(tw(|f| f.st.jobs[0].epoch = 6), No(R7, "epoch"))]
#[case::deny_before_not_before(tw(|f| f.now = 500), No(R7, "not_before"))]
#[case::deny_after_not_after(tw(|f| f.now = 300_001), No(R7, "not_before"))]
#[case::deny_kind_is_not_purpose(tw(|f| f.job_purpose = JobKind::Replay), No(R7, "purpose"))]
#[case::deny_no_such_job(tw(|f| f.job_id = "job-404"), No(R7, "no such job"))]
#[case::deny_requester_not_entitled(tw(|f| f.st.entitlements[0].suspended = true), No(R7, "entitlement"))]
#[case::deny_scope_not_in_job_row(tw(|f| f.claim.scope = rust_dataplane_authorise::ids::ScopeName::Cache), No(Eq7, "row's scopes"))]
#[case::deny_other_tenant(tw(|f| f.claim.tenant = tenant("t2")), No(Eq1, "job tenant"))]
#[case::deny_state_not_fresh(tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Quiet { head_age: 10 }), No(R7, "FRESH"))]
#[case::accept_disabled_tenant_statutory_right(tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), Yes)]
#[case::accept_uninstalled_and_denied_bundle_statutory_right(tw(|f| { f.st.installs.clear(); f.bundle_mut("app-a").denied = true; }), Yes)]
fn r7_job(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R7, t, want);
}

#[rstest]
#[case::accept_after_cancel_window(tw(|_| {}), Yes)]
#[case::deny_inside_cancel_window(tw(|f| f.first_seen = 50_000), No(R8, "cancel window"))]
#[case::deny_after_not_after(tw(|f| f.now = 200_001), No(R8, "cancel window"))]
#[case::deny_first_seen_not_mac_checked(tw(|f| f.first_seen_proof = Proof::chain_verified(KeyClass::State, kid("signer"))), No(R8, "MAC"))]
#[case::deny_not_fresh_blind(tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 1, head_age: 0 }), No(R8, "FRESH"))]
#[case::deny_cancelled(tw(|f| f.st.erasures[0].status = RowStatus::Cancelled), No(R8, "cancelled"))]
#[case::deny_epoch(tw(|f| f.st.erasures[0].epoch = 6), No(R8, "epoch"))]
#[case::deny_entitlement_missing(tw(|f| f.st.entitlements.clear()), No(R8, "entitlement"))]
#[case::accept_disabled_tenant_statutory_right(tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), Yes)]
fn r8_erase(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R8, t, want);
}

#[rstest]
#[case::accept_flagged_scope(tw(|_| {}), Yes)]
#[case::deny_scope_not_flagged(tw(|f| f.claim.scope = rust_dataplane_authorise::ids::ScopeName::Stream), No(R9, "hook flag"))]
#[case::deny_entitlement_suspended(tw(|f| f.st.entitlements[0].suspended = true), No(R9, "hook flag"))]
#[case::deny_not_from_in_pod_socket(tw(|f| f.hook_proof = Proof::peer_identity()), No(R9, "in-pod socket"))]
#[case::deny_tenant_disabled(tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), No(Eq1, "not active"))]
fn r9_hook(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R9, t, want);
}
