//! Baseline sanity: every scenario's untouched baseline must be accepted.
#![allow(clippy::unwrap_used, clippy::expect_used)]
mod common;
use common::*;
use rstest::rstest;

#[rstest]
#[case::r1(Which::R1)]
#[case::r2a(Which::R2a)]
#[case::r2b(Which::R2b)]
#[case::r2b_wide(Which::R2bWide)]
#[case::r3(Which::R3)]
#[case::r4(Which::R4)]
#[case::r4_event(Which::R4Event)]
#[case::r4_timer(Which::R4Timer)]
#[case::r5(Which::R5)]
#[case::r5_event(Which::R5Event)]
#[case::r5_global(Which::R5Global)]
#[case::r6_direct(Which::R6Direct)]
#[case::r6_hop2_entry(Which::R6Hop2Entry)]
#[case::r6_hop2_call(Which::R6Hop2Call)]
#[case::r6_hop2_direct(Which::R6Hop2Direct)]
#[case::r6_wide(Which::R6Wide)]
#[case::r7(Which::R7)]
#[case::r8(Which::R8)]
#[case::r9(Which::R9)]
fn baseline_accepts(#[case] w: Which) {
    let r = Fx::new(w).run();
    check(r, Expect::Ok);
}
