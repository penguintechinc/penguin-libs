//! Round 7 owner answers: subscriber class (AMBIGUITY-14), hop 2 over any first hop
//! (AMBIGUITY-15) and per-RPC read freshness (AMBIGUITY-7). Each answer has accepts and denies.
#![allow(clippy::unwrap_used, clippy::expect_used)]
mod common;
use rust_dataplane_rust_dataplane_authorise::deny::Rule::*;
use rust_dataplane_rust_dataplane_authorise::state::{Class, Subscription, TenantSel};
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

/// Makes `src-hook` (team-scoped integration) a service-class source subscribed by `gw-sub`.
fn service_source_on_team(f: &mut Fx) {
    f.st.sources[1].class = Class::Service;
    f.st.subscriptions.push(Subscription {
        tenant: TenantSel::One(tenant("t1")),
        bundle: bundle("gw-sub"),
        src: src("src-hook"),
        class: Class::Service,
        active: true,
    });
}

/// A service-class `gw-sub` calling `tool-y` across pods under its global grant, rooted at the
/// team-scoped integration `src-hook` (the link carries the empty team).
fn service_on_team_call(f: &mut Fx) {
    service_rooted(f, "tool-y", "y:call");
    f.event.src = src("src-hook");
    f.event.team = team("team-a");
    f.hdr_team = team("team-a");
    service_source_on_team(f);
}

#[rstest]
#[case::accept_service_class_on_team_scoped_integration_call(
    Which::R5Event,
    tw(service_on_team_call),
    Yes
)]
#[case::deny_service_class_link_names_another_team(Which::R5Event, tw(|f| { service_on_team_call(f); f.claim.links[0].team = team("team-b"); f.proof.team = team("team-b"); }), No(Eq2, "link team differs"))]
#[case::deny_service_class_without_subscription(Which::R5Event, tw(|f| { service_on_team_call(f); f.st.subscriptions.retain(|s| s.bundle.as_str() != "gw-sub"); }), No(Eq3, "subscription"))]
#[case::accept_service_class_in_delivery_set(Which::R2b, tw(|f| { service_source_on_team(f); f.claim.scope = sc_b("gw-sub"); }), Yes)]
#[case::drop_app_class_from_service_source_delivery_set(Which::R2b, tw(|f| { service_source_on_team(f); }), No(Eq7, "not in the authorised set"))]
#[case::deny_app_class_on_tenant_wide_integration_call(Which::R4Event, tw(|f| { f.st.integrations[0].team = None; f.event.team = None; f.hdr_team = None; f.claim.links[0].team = None; }), No(Eq2, "service-class subscribers only"))]
#[case::unadmitted_subscriber_dropped_event_still_served(Which::R2bWide, tw(|f| f.st.subscriptions.push(Subscription { tenant: TenantSel::One(tenant("t1")), bundle: bundle("app-a"), src: src("src-wide"), class: Class::App, active: true })), Yes)]
#[case::dropped_subscriber_gets_no_scope(Which::R2bWide, tw(|f| f.claim.scope = sc_b("app-a")), No(Eq7, "not in the authorised set"))]
fn subscriber_class(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::accept_hop2_after_user_origin_r1(tw(|_| {}), Yes)]
#[case::accept_hop2_after_timer_origin_r3(tw(|f| f.origin_sel = OriginSel::Timer), Yes)]
#[case::accept_hop2_after_event_entry_r2(tw(|f| f.origin_sel = OriginSel::Event), Yes)]
#[case::deny_hop2_after_direct_origin_bad_first_hop(tw(|f| f.user_class = rust_dataplane_authorise::verified::KeyClass::Fallback), No(R1, "sts key class"))]
#[case::deny_hop2_after_direct_origin_tenant_inactive(tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), No(Eq1, "not active"))]
#[case::deny_hop2_after_direct_origin_non_empty_team(tw(|f| f.claim.links[1].team = team("team-a")), No(Eq2, "empty team"))]
#[case::deny_hop2_after_direct_origin_wrong_caller(tw(|f| f.claim.links[1].caller = rust_dataplane_authorise::evidence::CallerRef { id: bundle("loc-b"), digest: d(6) }), No(Eq3, "hop-2 caller"))]
#[case::deny_hop2_after_direct_origin_leaf_holds_grants(tw(|f| f.st.grants.push(f.st.grants[0].clone().with_caller("svc-l", 5))), No(Eq10, "hop-2 leaf"))]
#[case::deny_hop2_after_direct_origin_token_lacks_leaf_scope(tw(|f| { f.user.scopes.remove(&rs("l:call")); }), No(Eq6, "required_scope"))]
#[case::deny_hop2_depth_three(tw(|f| f.claim.links.push(f.claim.links[1].clone())), No(Eq10, "depth"))]
fn hop2_over_direct_origin(#[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(Which::R6Hop2Direct, t, want);
}

const FAR: i64 = 100_000;

#[rstest]
// R9 is a native in-pod flow: no freshness dependency, however stale the read.
#[case::r9_passes_when_blind_and_stale(Which::R9, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: FAR, head_age: 0 }), Yes)]
#[case::r9_passes_when_withheld_and_stale(Which::R9, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Withheld { read_age: FAR, head_age: 0 }), Yes)]
#[case::r9_passes_when_quiet_and_stale(Which::R9, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Quiet { head_age: FAR }), Yes)]
// R1 to R6 take the broker rule.
#[case::r1_denies_when_blind_past_bound(Which::R1, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 301, head_age: 0 }), No(rust_dataplane_authorise::deny::Rule::Freshness, "freshness bound"))]
#[case::r1_passes_when_blind_within_bound(Which::R1, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 300, head_age: 0 }), Yes)]
#[case::r1_denies_when_withheld_past_bound(Which::R1, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Withheld { read_age: FAR, head_age: 0 }), No(rust_dataplane_authorise::deny::Rule::Freshness, "freshness bound"))]
#[case::r1_denies_when_quiet_past_bound(Which::R1, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Quiet { head_age: 3601 }), No(rust_dataplane_authorise::deny::Rule::Freshness, "freshness bound"))]
#[case::r1_passes_when_quiet_within_bound(Which::R1, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Quiet { head_age: 3600 }), Yes)]
#[case::r5_denies_stale_for_a_dangerous_scope(Which::R5, tw(|f| { f.bundle_mut("tool-b").dangerous = true; f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 31, head_age: 0 }; }), No(rust_dataplane_authorise::deny::Rule::Freshness, "freshness bound"))]
#[case::r5_passes_the_same_age_when_not_dangerous(Which::R5, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 31, head_age: 0 }), Yes)]
#[case::r5_passes_dangerous_within_thirty_seconds(Which::R5, tw(|f| { f.bundle_mut("tool-b").dangerous = true; f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 30, head_age: 0 }; }), Yes)]
#[case::r6_denies_when_blind_past_bound(Which::R6Direct, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: FAR, head_age: 0 }), No(rust_dataplane_authorise::deny::Rule::Freshness, "freshness bound"))]
// R7 and R8 stay FRESH only.
#[case::r7_denies_when_blind_even_if_young(Which::R7, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Blind { read_age: 1, head_age: 0 }), No(R7, "FRESH"))]
#[case::r8_denies_when_quiet_even_if_young(Which::R8, tw(|f| f.freshness = rust_dataplane_authorise::state::Freshness::Quiet { head_age: 1 }), No(R8, "FRESH"))]
fn freshness_per_rpc(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

#[rstest]
#[case::global_tool_needs_an_active_tenant(Which::R5Global, tw(|f| { f.st.tenants.insert(tenant("t1"), false); }), No(Eq1, "not active"))]
#[case::global_tool_with_an_active_tenant(Which::R5Global, tw(|_| {}), Yes)]
fn global_tool_tenant_status(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}
