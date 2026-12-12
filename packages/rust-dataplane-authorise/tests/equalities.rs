//! One accept and at least one deny per equality EQ1 to EQ10 of annex 4.3,
//! exercised through whichever row cites it. Deny cases assert rule and reason.
#![allow(clippy::unwrap_used, clippy::expect_used)]
mod common;
use rust_dataplane_rust_dataplane_authorise::deny::Rule::*;
use rust_dataplane_rust_dataplane_authorise::evidence::{CallerRef, Purpose};
use rust_dataplane_rust_dataplane_authorise::ids::ScopeName;
use rust_dataplane_rust_dataplane_authorise::state::*;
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
#[case::accept_one_tenant_everywhere(Which::R1, tw(|_| {}), Yes)]
#[case::accept_global_service_grant_carries_star(Which::R6Hop2Call, tw(|_| {}), Yes)]
#[case::deny_request_tenant_differs_from_origin(Which::R1, tw(|f| f.claim.tenant = tenant("t2")), No(Eq1, "request tenant"))]
#[case::deny_tenant_inactive(Which::R1, tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), No(Eq1, "not active"))]
#[case::deny_header_tenant_differs(Which::R4, tw(|f| f.hdr_tenant = tenant("t2")), No(Eq1, "request tenant"))]
#[case::deny_schedule_tenant_differs(Which::R3, tw(|f| f.st.schedules[0].tenant = tenant("t2")), No(Eq1, "request tenant"))]
#[case::deny_event_tenant_differs(Which::R2a, tw(|f| f.event.tenant = tenant("t2")), No(Eq1, "request tenant"))]
#[case::deny_grant_for_other_tenant(Which::R5, tw(|f| f.st.grants[1].tenant = TenantSel::One(tenant("t2"))), No(Eq6, "no active tool.call grant"))]
fn eq1_tenant(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_user_team_equals_link_install_grant(Which::R5, tw(|_| {}), Yes)]
#[case::accept_event_team_is_integrations(Which::R2b, tw(|_| {}), Yes)]
#[case::accept_timer_team_from_schedule(Which::R3, tw(|_| {}), Yes)]
#[case::deny_link_team_differs_from_origin(Which::R1, tw(|f| f.claim.links[0].team = team("team-b")), No(Eq2, "origin team"))]
#[case::deny_header_team_differs(Which::R4, tw(|f| f.hdr_team = team("team-b")), No(Eq2, "header team"))]
#[case::deny_timer_team_not_schedules(Which::R3, tw(|f| f.claim.links[0].team = team("team-b")), No(Eq2, "schedule team"))]
#[case::deny_event_team_not_integrations(Which::R2a, tw(|f| f.event.team = team("team-b")), No(Eq2, "integration's team"))]
#[case::deny_install_in_other_team(Which::R1, tw(|f| f.st.installs[0].team = team("team-b")), No(R1, "app-install"))]
#[case::deny_grant_team_differs(Which::R5, tw(|f| f.st.grants[1].team = team("team-b")), No(Eq6, "no active tool.call grant"))]
#[case::deny_tenant_wide_integration_for_app_class_subscriber(Which::R4Event, tw(|f| { f.st.integrations[0].team = None; f.event.team = None; f.hdr_team = None; f.claim.links[0].team = None; }), No(Eq2, "service-class subscribers only"))]
fn eq2_team(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_id_and_digest_equal_active_bundle(Which::R4, tw(|_| {}), Yes)]
#[case::accept_event_subscription_class_matches(Which::R4Event, tw(|_| {}), Yes)]
#[case::deny_digest_differs(Which::R5, tw(|f| { f.claim.links[0].caller.digest = d(9); f.proof.caller_bundle.digest = d(9); }), No(Eq3, "digest"))]
#[case::deny_digest_differs_in_r1(Which::R1, tw(|f| f.claim.links[0].caller.digest = d(9)), No(Eq3, "digest"))]
#[case::deny_entry_caller_not_claimed_caller(Which::R4, tw(|f| f.entry_caller = CallerRef { id: bundle("app-a"), digest: d(9) }), No(Eq3, "entry caller"))]
#[case::deny_bundle_version_denied(Which::R4, tw(|f| f.bundle_mut("app-a").denied = true), No(Eq3, "no active"))]
#[case::deny_bundle_version_inactive(Which::R4, tw(|f| f.bundle_mut("app-a").active = false), No(Eq3, "no active"))]
#[case::deny_user_origin_app_not_caller(Which::R1, tw(|f| f.user.app = bundle("loc-b")), No(Eq3, "origin app"))]
#[case::deny_timer_schedule_app_not_caller(Which::R3, tw(|f| f.st.schedules[0].app = bundle("loc-b")), No(Eq3, "schedule app"))]
#[case::deny_event_caller_has_no_subscription(Which::R4Event, tw(|f| f.st.subscriptions.clear()), No(Eq3, "subscription"))]
#[case::deny_event_subscription_class_differs_from_source(Which::R4Event, tw(|f| f.st.subscriptions[0].class = Class::Service), No(Eq3, "subscription"))]
#[case::deny_event_subscription_revoked(Which::R4Event, tw(|f| f.st.subscriptions[0].active = false), No(Eq3, "subscription"))]
fn eq3_caller(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_signed_rows_enable_the_bundle(Which::R5, tw(|_| {}), Yes)]
#[case::accept_enabled_by_signed_row_not_in_manifest(Which::R5, tw(|f| { f.st.manifest_default.clear(); f.st.enablement.insert(bundle("tool-b"), true); }), Yes)]
#[case::deny_writer_does_not_host_caller_event_origin(Which::R5Event, tw(|f| f.bundle_mut("app-a").pod_type = pod("svc-c")), No(Eq4, "does not host the caller"))]
#[case::deny_writer_does_not_host_caller_user_origin_is_reported_as_eq5(Which::R5, tw(|f| f.bundle_mut("app-a").pod_type = pod("svc-c")), No(Eq5, "does not host the origin app"))]
#[case::deny_requester_does_not_host_tool_bundle(Which::R5, tw(|f| f.bundle_mut("tool-b").pod_type = pod("svc-c")), No(Eq4, "does not host the tool"))]
#[case::deny_tool_inactive(Which::R5, tw(|f| f.tool_mut("tool-y").active = false), No(Eq4, "not active"))]
#[case::deny_tool_unknown(Which::R5, tw(|f| f.st.tools.retain(|t| t.id.as_str() != "tool-y")), No(Eq4, "unknown tool"))]
#[case::deny_signed_row_disables_bundle(Which::R5, tw(|f| { f.st.enablement.insert(bundle("tool-b"), false); }), No(Eq4, "signed rows"))]
#[case::deny_not_in_default_manifest(Which::R5, tw(|f| f.st.manifest_default.clear()), No(Eq4, "signed rows"))]
#[case::deny_posthog_or_env_cannot_widen_signed_disable(Which::R5, tw(|f| { f.st.enablement.insert(bundle("tool-b"), false); f.local_enabled.insert(bundle("tool-b")); }), No(Eq4, "signed rows"))]
#[case::deny_posthog_or_env_cannot_widen_manifest_gap(Which::R5, tw(|f| { f.st.manifest_default.clear(); f.local_enabled.insert(bundle("tool-b")); }), No(Eq4, "signed rows"))]
#[case::accept_local_narrowing_is_not_checked_here(Which::R5, tw(|f| f.local_enabled.clear()), Yes)]
fn eq4_hosting_and_enablement(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_event_writer_in_deliver_to(Which::R4Event, tw(|_| {}), Yes)]
#[case::accept_timer_window_pod_type(Which::R3, tw(|_| {}), Yes)]
#[case::deny_user_origin_app_not_hosted_on_writer(Which::R4, tw(|f| f.writer = leaf_raw("a-leaf", "svc-c", &[Purpose::Writer])), No(Eq5, "does not host the origin app"))]
#[case::deny_entry_target_not_requester(Which::R4, tw(|f| f.hdr_target = pod("svc-a")), No(Eq5, "target_pod_type"))]
#[case::deny_event_writer_not_in_deliver_to(Which::R4Event, tw(|f| f.st.integrations[0].deliver_to.clear()), No(Eq5, "deliver_to"))]
#[case::deny_timer_window_on_other_pod(Which::R3, tw(|f| f.st.windows[0].pod_type = pod("svc-b")), No(Eq5, "window pod type"))]
#[case::deny_timer_writer_not_window_pod(Which::R4Timer, tw(|f| f.st.windows[0].pod_type = pod("svc-b")), No(Eq5, "window pod type"))]
fn eq5_targets(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_grant_names_required_scope(Which::R5, tw(|_| {}), Yes)]
#[case::accept_global_service_grant_tenant_star_empty_team(Which::R6Hop2Entry, tw(|_| {}), Yes)]
#[case::deny_no_grant(Which::R5, tw(|f| f.st.grants.clear()), No(Eq6, "no active tool.call grant"))]
#[case::deny_grant_revoked(Which::R5, tw(|f| f.st.grants[1].active = false), No(Eq6, "no active tool.call grant"))]
#[case::deny_grant_names_another_required_scope(Which::R5, tw(|f| f.st.grants[1].required_scope = rs("other:call")), No(Eq6, "no active tool.call grant"))]
#[case::deny_grant_for_other_caller_digest(Which::R5, tw(|f| f.st.grants[1].bundle_digest = d(8)), No(Eq6, "no active tool.call grant"))]
#[case::deny_tenant_star_grant_for_app_class_caller(Which::R5, tw(|f| { f.st.grants[1].tenant = TenantSel::Any; f.st.grants[1].team = team("team-a"); }), No(Eq6, "no active tool.call grant"))]
#[case::deny_tool_declares_no_required_scope(Which::R5, tw(|f| f.tool_mut("tool-y").required_scope = None), No(Eq6, "no required_scope"))]
#[case::deny_required_scope_missing_from_user_token(Which::R5, tw(|f| { f.user.scopes.remove(&rs("y:call")); }), No(Eq6, "user token scopes"))]
#[case::deny_origin_kind_not_in_tool_origin_kinds(Which::R5, tw(|f| { f.tool_mut("tool-y").origin_kinds.remove(&OriginKind::User); }), No(Eq6, "origin_kinds"))]
fn eq6_grant(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_store_from_manifest_is_in_scopeset(Which::R5, tw(|f| f.claim.scope = ScopeName::Cache), Yes)]
#[case::accept_stream_with_entry(Which::R4, tw(|f| f.claim.scope = ScopeName::Stream), Yes)]
#[case::deny_scope_not_in_set(Which::R5, tw(|f| f.claim.scope = sc_b("glob-b")), No(Eq7, "not in the authorised set"))]
#[case::deny_stream_not_in_sync_scopeset(Which::R5, tw(|f| f.claim.scope = ScopeName::Stream), No(Eq7, "not in the authorised set"))]
#[case::deny_store_not_declared_in_manifest(Which::R5Global, tw(|f| f.claim.scope = ScopeName::Cache), No(Eq7, "not in the authorised set"))]
#[case::deny_requester_does_not_hold_entitlement(Which::R5, tw(|f| f.st.entitlements.retain(|e| e.pod_type.as_str() != "svc-b")), No(Eq7, "entitlement"))]
#[case::deny_entitlement_suspended(Which::R5, tw(|f| f.st.entitlements[1].suspended = true), No(Eq7, "entitlement"))]
#[case::deny_entitlement_lacks_the_scope(Which::R5, tw(|f| { f.st.entitlements[1].scopes.remove(&sc_b("tool-b")); }), No(Eq7, "entitlement"))]
#[case::deny_entitlement_is_for_other_tenant(Which::R5, tw(|f| f.st.entitlements[1].tenant = tenant("t2")), No(Eq7, "entitlement"))]
fn eq7_scope(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_digests_equal(Which::R4, tw(|_| {}), Yes)]
#[case::deny_origin_digest(Which::R4, tw(|f| f.origin_bytes_digest = d(51)), No(Eq8, "origin_digest"))]
#[case::deny_ciphertext_digest(Which::R4, tw(|f| f.ct_digest = d(61)), No(Eq8, "ciphertext"))]
#[case::deny_event_entry_origin_digest(Which::R2b, tw(|f| f.origin_bytes_digest = d(51)), No(Eq8, "origin_digest"))]
fn eq8_digest(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_token_exactly_at_exp_plus_skew(Which::R1, tw(|f| f.user.exp = NOW - 5), Yes)]
#[case::deny_token_one_second_past_skew(Which::R1, tw(|f| f.user.exp = NOW - 6), No(Eq9, "user origin"))]
#[case::deny_token_not_yet_valid(Which::R1, tw(|f| { f.user.iat = NOW + 6; f.user.exp = NOW + 100; }), No(Eq9, "user origin"))]
#[case::deny_user_token_lifetime_over_300s(Which::R1, tw(|f| f.user.exp = NOW + 400), No(Eq9, "user origin"))]
#[case::deny_event_token_lifetime_over_420s(Which::R2a, tw(|f| f.event.exp = NOW + 500), No(Eq9, "event origin"))]
#[case::accept_entry_exactly_at_queue_age(Which::R4, tw(|f| { f.hdr_signed_at = NOW - 300; f.user.iat = NOW - 301; f.user.exp = NOW - 100; }), Yes)]
#[case::deny_entry_one_second_over_queue_age(Which::R4, tw(|f| f.hdr_signed_at = NOW - 301), No(Eq9, "entry age"))]
#[case::deny_event_entry_age_capped_at_300_even_if_tool_allows_more(Which::R4Event, tw(|f| { f.tool_mut("tool-x").max_queue_age = 3600; f.hdr_signed_at = NOW - 350; f.event.iat = NOW - 360; f.event.exp = NOW - 200; }), No(Eq9, "entry age"))]
#[case::accept_user_entry_age_up_to_tool_queue_age(Which::R4, tw(|f| { f.tool_mut("tool-x").max_queue_age = 3600; f.hdr_signed_at = NOW - 350; f.user.iat = NOW - 360; f.user.exp = NOW - 100; }), Yes)]
#[case::deny_tool_queue_age_capped_at_3600(Which::R4, tw(|f| { f.tool_mut("tool-x").max_queue_age = 9000; f.hdr_signed_at = NOW - 3601; }), No(Eq9, "entry age"))]
#[case::deny_timer_tick_before_window_start(Which::R3, tw(|f| { f.st.windows[0].valid_from = 99_970; f.st.windows[0].cadence = Cadence::Interval { anchor: 99_960, interval_s: 30 }; f.tick.tick = 99_960; }), No(R3, "cadence"))]
fn eq9_time(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_non_pii_tool_cross_pod(Which::R5, tw(|_| {}), Yes)]
#[case::accept_pii_tool_same_pod_service_rooted_chain(Which::R6Wide, tw(|_| {}), Yes)]
#[case::accept_non_pii_tool_cross_pod_service_rooted(Which::R5Event, tw(|f| service_rooted(f, "tool-y", "y:call")), Yes)]
#[case::deny_pii_tool_across_pods_r5_service_rooted(Which::R5Event, tw(|f| service_rooted(f, "tool-pii", "p:call")), No(Eq10, "across pods"))]
#[case::deny_pii_tool_across_pods_r4_service_rooted(Which::R4Event, tw(|f| { service_rooted(f, "tool-x", "x:call"); f.tool_mut("tool-x").returns_pii = true; }), No(Eq10, "across pods"))]
#[case::deny_pii_tool_user_rooted_chain_r5(Which::R5, tw(|f| { f.proof.tool = tool("tool-pii"); f.claim.links[0].tool = Some(tool("tool-pii")); }), No(Eq10, "app-class origin"))]
#[case::deny_pii_tool_event_from_app_class_source(Which::R5Event, tw(|f| { f.proof.tool = tool("tool-pii"); f.claim.links[0].tool = Some(tool("tool-pii")); }), No(Eq10, "app-class origin"))]
#[case::deny_pii_tool_same_pod_app_rooted_chain(Which::R6Direct, tw(|f| f.tool_mut("tool-local").returns_pii = true), No(Eq10, "app-class origin"))]
#[case::deny_depth_three(Which::R6Hop2Call, tw(|f| f.claim.links.push(f.claim.links[1].clone())), No(Eq10, "depth"))]
#[case::deny_hop2_leaf_holds_grants(Which::R6Hop2Entry, tw(|f| f.st.grants.push(f.st.grants[0].clone().with_caller("svc-l", 5))), No(Eq10, "hop-2 leaf"))]
fn eq10_structure(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}
