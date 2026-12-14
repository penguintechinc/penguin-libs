//! Cases taken from the round-4 outside review and round 5 disposition. Each test
//! names the finding it reproduces: `note-r4-<note>-answer.md` item, or the annex
//! 12 decision it guards.
#![allow(clippy::unwrap_used, clippy::expect_used)]
mod common;
use common::Expect::{Deny as No, Ok as Yes};
use common::*;
use rstest::rstest;
use rust_dataplane_authorise::approval::*;
use rust_dataplane_authorise::deny::Rule::{self, *};
use rust_dataplane_authorise::evidence::{Purpose, Role};
use rust_dataplane_authorise::ids::ScopeName;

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
// r4-03 item 10a, D58: a broker asserts a peer pod type the call proof does not carry.
#[case::r4_03_10a_claimed_peer_differs_from_proof(Which::R5, tw(|f| f.claim.claimed_peer_pod = Some(pod("svc-process"))), No(R5, "claimed peer pod type"))]
#[case::r4_03_10a_claimed_peer_equal_to_proof_is_fine(Which::R5, tw(|f| f.claim.claimed_peer_pod = Some(pod("svc-a"))), Yes)]
// r4-all, G2(e): a compromised svc-gateway claims W = svc-process to unwrap gateway tool DEKs.
#[case::r4_all_g2e_gateway_proof_claims_other_peer(Which::R5, tw(|f| { f.proof.leaf = leaf_v("gw-leaf", "svc-gateway", &[Purpose::Writer]); f.proof.caller_pod = pod("svc-gateway"); f.claim.claimed_peer_pod = Some(pod("svc-process")); }), No(R5, "claimed peer pod type"))]
// r4-03 item 1, round 5 fix 1: a bare event token is not evidence of a scope.
#[case::r4_03_1_bare_event_token_alone(Which::Bare, tw(|_| {}), No(R2, "origin only"))]
// r4-03 item 1: R4 must check EVENT_MINT on svc-gateway for the carried origin, not WRITER.
#[case::r4_03_1_event_origin_minted_by_writer_only_leaf(Which::R4Event, tw(|f| f.event_minter = leaf_raw("a-leaf", "svc-a", &[Purpose::Writer])), No(R2, "required purpose"))]
#[case::r4_03_1_event_origin_minter_not_on_gateway(Which::R4Event, tw(|f| f.event_minter = leaf_raw("a-leaf", "svc-a", &[Purpose::Writer, Purpose::EventMint])), No(R2, "not on svc-gateway"))]
#[case::r4_03_1_event_origin_minter_ca_cert(Which::R5Event, tw(|f| f.event_minter.ca = true), No(R2, "CA cert"))]
// r4-all section 2 / round 5 D58: hop 2 needs both links and an R4 or R5 first hop.
#[case::r4_all_hop2_accepts_both_links_over_call(Which::R6Hop2Call, tw(|_| {}), Yes)]
#[case::r4_all_hop2_two_identical_links_over_direct_origin(Which::R6Direct, tw(|f| { f.claim.links.push(f.claim.links[0].clone()); }), No(Eq3, "hop-2 caller"))]
#[case::r4_all_hop2_second_link_alone(Which::R6Hop2Call, tw(|f| { f.claim.links.remove(0); }), No(R6, "exactly two"))]
#[case::r4_all_hop2_first_hop_without_origin(Which::R6Hop2Call, tw(|f| { f.origin_sel = OriginSel::None; f.claim.links[0] = common::global_first_link(); f.proof.tool = tool("tool-g"); f.proof.origin_digest = None; f.sync_origin_bytes_digest = None; }), No(R6, "origin-rooted"))]
// r4-03 item 7, D58: Unwrap for a tenant_scoped=false tool is refused at the key service.
#[case::r4_03_7_unwrap_global_tool_key_service_refuses(Which::R5Global, tw(|f| f.role = Role::KeyService), No(R5, "Unwrap is refused"))]
#[case::r4_03_7_global_tool_broker_runs_r5_alone(Which::R5Global, tw(|_| {}), Yes)]
#[case::r4_03_7_global_tool_never_gets_tenant_stores(Which::R5Global, tw(|f| f.claim.scope = ScopeName::Stream), No(Eq7, "not in the authorised set"))]
#[case::r4_03_7_global_tool_not_deliverable_async(Which::R4, tw(|f| { f.entry_tool = tool("tool-g"); f.claim.links[0].tool = Some(tool("tool-g")); }), No(R4, "async"))]
// r4-03 item 4, D59: PostHog or env must not widen signed enablement.
#[case::r4_03_4_posthog_enables_what_signed_rows_disable(Which::R5, tw(|f| { f.st.enablement.insert(bundle("tool-b"), false); f.local_enabled.insert(bundle("tool-b")); }), No(Eq4, "signed rows"))]
#[case::r4_03_4_posthog_enables_what_manifest_omits(Which::R5, tw(|f| { f.st.manifest_default.clear(); f.local_enabled.insert(bundle("tool-b")); }), No(Eq4, "signed rows"))]
#[case::r4_03_4_dangerous_bundle_signed_enabled_is_not_narrowed_here(Which::R5, tw(|f| { f.bundle_mut("tool-b").dangerous = true; f.local_enabled.clear(); }), Yes)]
// r4-all round 4 critical 3 / fix 2: app bundles reach stream and cache through the manifest stores field.
#[case::r4_all_app_bundle_reaches_cache_via_manifest_stores(Which::R1, tw(|f| f.claim.scope = ScopeName::Cache), Yes)]
#[case::r4_all_app_bundle_has_no_stream_unless_declared(Which::R1, tw(|f| f.claim.scope = ScopeName::Stream), No(Eq7, "not in the authorised set"))]
// r4-03 item 9: a timer origin is app-class for EQ10, though no source row carries a class.
#[case::r4_03_9_timer_rooted_chain_is_app_class(Which::R4Timer, tw(|f| f.tool_mut("tool-x").returns_pii = true), No(Eq10, "app-class origin"))]
// r4-all round 4 finding 4: the FORK hazard is outside the table, but a retired window must not authorise.
#[case::r4_all_retired_timer_window_does_not_authorise(Which::R3, tw(|f| f.st.windows[0].retired = true), No(R3, "retired"))]
// D61: a machine+jwt fallback-class signature is never an origin or a proof.
#[case::d61_fallback_key_cannot_sign_a_user_origin(Which::R1, tw(|f| f.user_class = rust_dataplane_authorise::verified::KeyClass::Fallback), No(R1, "sts key class"))]
#[case::d61_fallback_key_cannot_sign_a_call_proof(Which::R5, tw(|f| f.proof_class = rust_dataplane_authorise::verified::KeyClass::Fallback), No(R5, "stapled leaf"))]
fn review_findings(#[case] w: Which, #[case] t: fn(&mut Fx), #[case] want: Expect) {
    run(w, t, want);
}

fn tid(s: &str) -> rust_dataplane_authorise::ids::TenantId {
    tenant(s)
}

#[allow(clippy::too_many_arguments)]
fn case(
    class: OpClass,
    row: RowScope,
    approver: Approver,
    sys: u32,
    ten: u32,
    switch: bool,
    relax: Relaxable,
    after: Option<i64>,
) -> Case {
    Case {
        class,
        row,
        approver,
        system_qualified: sys,
        tenant_qualified: ten,
        cross_tenant_switch_on: switch,
        relaxable: relax,
        system_relaxed_after: after,
        tenant_relaxed_after: after,
        now: 1000,
    }
}

#[rstest]
// r4-03 item 2, D60: one system admin must not act alone in another tenant.
#[case::d60_two_system_admins_make_cross_tenant_a1_op_two_person(case(OpClass::A1, RowScope::Tenant(tid("t1")), Approver::SystemAdmin, 2, 3, true, Relaxable::No, None), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::d60_lone_system_admin_keeps_row_class_a1(case(OpClass::A1, RowScope::Tenant(tid("t1")), Approver::SystemAdmin, 1, 3, true, Relaxable::No, None), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::d60_switch_disabled_falls_back_to_a1(case(OpClass::A1, RowScope::Tenant(tid("t1")), Approver::SystemAdmin, 2, 3, false, Relaxable::No, None), Ok(Need { approvers: 1, system_admins_only: false }))]
#[case::d60_own_tenant_admin_stays_a1_even_with_two_system_admins(case(OpClass::A1, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 3, true, Relaxable::No, None), Ok(Need { approvers: 1, system_admins_only: false }))]
#[case::a2_on_tenant_row_with_two_tenant_admins_stays_a2(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 2, true, Relaxable::No, None), Ok(Need { approvers: 2, system_admins_only: false }))]
#[case::a2_with_lone_tenant_admin_needs_two_system_admins(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 1, true, Relaxable::No, None), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::system_row_is_system_admins_only(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 3, 0, true, Relaxable::No, None), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::d49_network_range_relaxes_for_lone_system_admin_after_cooling_off(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 1, 0, true, Relaxable::NetworkRangeCreate, Some(900)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::d49_never_relaxes_during_cooling_off(
    case(
        OpClass::A2,
        RowScope::System,
        Approver::SystemAdmin,
        1,
        0,
        true,
        Relaxable::NetworkRangeCreate,
        Some(2000)
    ),
    Err(Rule::Approval)
)]
#[case::d49_never_relaxes_at_two_qualified(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 2, 0, true, Relaxable::NetworkRangeCreate, None), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::d49_lone_tenant_admin_adds_second_admin(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 1, 1, true, Relaxable::AddSecondAdmin, None), Ok(Need { approvers: 1, system_admins_only: false }))]
#[case::d49_lone_tenant_admin_adds_second_admin_after_cooling_off(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 1, true, Relaxable::AddSecondAdmin, Some(900)), Ok(Need { approvers: 1, system_admins_only: false }))]
#[case::d49_lone_tenant_admin_adds_second_admin_not_during_cooling_off(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 1, true, Relaxable::AddSecondAdmin, Some(2000)), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::tenant_admin_cannot_approve_another_tenant(
    case(
        OpClass::A1,
        RowScope::Tenant(tid("t2")),
        Approver::TenantAdmin(tid("t1")),
        2,
        2,
        true,
        Relaxable::No,
        None
    ),
    Err(Rule::Approval)
)]
#[case::tenant_admin_cannot_approve_system_row(
    case(
        OpClass::A1,
        RowScope::System,
        Approver::TenantAdmin(tid("t1")),
        2,
        2,
        true,
        Relaxable::No,
        None
    ),
    Err(Rule::Approval)
)]
// AMBIGUITY-20 (round 6, annex 9 "Lone system admin"): below two qualified system admins an op that
// needs two system admins needs one after the cooling-off (now = 1000); before it, a denial.
#[case::lone_system_a2_system_row_relaxes_no_marker(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 1, 0, true, Relaxable::No, None), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::lone_system_a2_system_row_relaxes_just_after_cooling_off(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 1, 0, true, Relaxable::No, Some(999)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::lone_system_a2_system_row_relaxes_at_boundary(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 1, 0, true, Relaxable::No, Some(1000)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::lone_system_a2_system_row_denied_just_before_cooling_off(
    case(
        OpClass::A2,
        RowScope::System,
        Approver::SystemAdmin,
        1,
        0,
        true,
        Relaxable::No,
        Some(1001)
    ),
    Err(Rule::Approval)
)]
#[case::lone_system_a2_system_row_denied_during_cooling_off(
    case(
        OpClass::A2,
        RowScope::System,
        Approver::SystemAdmin,
        1,
        0,
        true,
        Relaxable::No,
        Some(2000)
    ),
    Err(Rule::Approval)
)]
#[case::no_system_admin_is_bootstrap_only(
    case(
        OpClass::A2,
        RowScope::System,
        Approver::SystemAdmin,
        0,
        0,
        true,
        Relaxable::No,
        None
    ),
    Err(Rule::Approval)
)]
#[case::two_system_admins_a2_system_row_stays_two(case(OpClass::A2, RowScope::System, Approver::SystemAdmin, 2, 0, true, Relaxable::No, Some(2000)), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::lone_tenant_a2_lone_system_relaxes_after_cooling_off(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 1, 1, true, Relaxable::No, Some(1000)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::lone_tenant_a2_lone_system_relaxes_no_marker(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 1, 1, true, Relaxable::No, None), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::lone_tenant_a2_lone_system_denied_just_before_cooling_off(
    case(
        OpClass::A2,
        RowScope::Tenant(tid("t1")),
        Approver::TenantAdmin(tid("t1")),
        1,
        1,
        true,
        Relaxable::No,
        Some(1001)
    ),
    Err(Rule::Approval)
)]
#[case::lone_tenant_a2_no_system_admin_denied(
    case(
        OpClass::A2,
        RowScope::Tenant(tid("t1")),
        Approver::TenantAdmin(tid("t1")),
        0,
        1,
        true,
        Relaxable::No,
        None
    ),
    Err(Rule::Approval)
)]
#[case::lone_tenant_a2_two_system_admins_stays_two(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::TenantAdmin(tid("t1")), 2, 1, true, Relaxable::No, Some(2000)), Ok(Need { approvers: 2, system_admins_only: true }))]
#[case::cross_tenant_a2_with_tenant_admins_relaxes_after_cooling_off(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::SystemAdmin, 1, 3, true, Relaxable::No, Some(1000)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::d60_cross_tenant_a2_lone_tenant_and_system_relaxes(case(OpClass::A2, RowScope::Tenant(tid("t1")), Approver::SystemAdmin, 1, 1, true, Relaxable::No, Some(1000)), Ok(Need { approvers: 1, system_admins_only: true }))]
#[case::d60_cross_tenant_a2_lone_tenant_denied_just_before_cooling_off(
    case(
        OpClass::A2,
        RowScope::Tenant(tid("t1")),
        Approver::SystemAdmin,
        1,
        1,
        true,
        Relaxable::No,
        Some(1001)
    ),
    Err(Rule::Approval)
)]
#[case::d60_cross_tenant_a1_lone_system_denied_during_cooling_off(
    case(
        OpClass::A1,
        RowScope::Tenant(tid("t1")),
        Approver::SystemAdmin,
        1,
        3,
        true,
        Relaxable::No,
        Some(2000)
    ),
    Err(Rule::Approval)
)]
fn approver_rule(#[case] c: Case, #[case] want: Result<Need, Rule>) {
    let got = approvers_needed(&c);
    match (got, want) {
        (Ok(g), Ok(w)) => assert_eq!(g, w),
        (Err(g), Err(w)) => assert_eq!(g.rule, w),
        (g, w) => panic!("got {g:?}, wanted {w:?}"),
    }
}
