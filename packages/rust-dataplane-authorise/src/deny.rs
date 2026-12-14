//! The result types: the authorised scope and the denial that names the failing rule.

use std::collections::BTreeSet;
use std::fmt;

use crate::ids::*;

/// The annex 4.2 row or annex 4.3 equality that failed. `Freshness` and `Claim`
/// cover the two checks the annex states outside a row (annex 5 state rule, and a
/// claim whose shape no row can evaluate).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Rule {
    /// Row R1: user origin direct.
    R1,
    /// Row R2: event origin (a, b or c).
    R2,
    /// Row R3: timer.
    R3,
    /// Row R4: stream entry.
    R4,
    /// Row R5: sync cross-pod call.
    R5,
    /// Row R6: same-pod call, including hop 2.
    R6,
    /// Row R7: job.
    R7,
    /// Row R8: erase.
    R8,
    /// Row R9: hook.
    R9,
    /// Equality 1: tenant.
    Eq1,
    /// Equality 2: team.
    Eq2,
    /// Equality 3: caller.
    Eq3,
    /// Equality 4: hosting and signed enablement.
    Eq4,
    /// Equality 5: targets.
    Eq5,
    /// Equality 6: grant.
    Eq6,
    /// Equality 7: scope and entitlement.
    Eq7,
    /// Equality 8: digests.
    Eq8,
    /// Equality 9: time.
    Eq9,
    /// Equality 10: structure.
    Eq10,
    /// Approver rule (annex 9).
    Approval,
    /// State freshness (annex 5).
    Freshness,
    /// Claim shape no row can evaluate.
    Claim,
}

/// A refusal: the first rule that failed and a fixed reason string.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Deny {
    /// The row or equality that failed.
    pub rule: Rule,
    /// Why, in a fixed string so tests can assert it.
    pub reason: &'static str,
}

impl Deny {
    /// Builds a denial for `rule`.
    /// The reason is a fixed string so tests can assert why a row refused.
    pub fn new(rule: Rule, reason: &'static str) -> Self {
        Self { rule, reason }
    }
}

impl fmt::Display for Deny {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "denied by {:?}: {}", self.rule, self.reason)
    }
}

impl std::error::Error for Deny {}

/// The authorisation: who may do what, as derived from signed state.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Scope {
    /// Row that authorised.
    pub row: Rule,
    /// Authorised tenant.
    pub tenant: TenantId,
    /// Authorised team.
    pub team: Option<TeamId>,
    /// Authorised caller bundle, when the row has one (not R2a, R7 to R9).
    pub caller: Option<BundleId>,
    /// Authorised tool, when the row has one (R4 to R6).
    pub tool: Option<ToolId>,
    /// The full scope set the evidence authorises.
    pub scopes: BTreeSet<ScopeName>,
    /// The requested scope, which EQ7 found inside `scopes`.
    pub granted: ScopeName,
}
