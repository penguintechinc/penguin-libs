//! Annex 9 approver counting (D40, D49, D54, D60), the part of the design the
//! signer alone applies. It is not an evidence-to-scope row, but the round-4
//! review attacked it with the same table, so it is modelled here as a pure
//! function over already-verified roster counts.

use crate::deny::{Deny, Rule};
use crate::ids::{Secs, TenantId};

/// Approval class of an operation (annex 3.2): only A1 and A2 need approvers.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpClass {
    /// One approver.
    A1,
    /// Two distinct approvers.
    A2,
}

/// Scope of the row being changed: decides who may approve.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RowScope {
    /// A system row: system admins only.
    System,
    /// A tenant row of this tenant.
    Tenant(TenantId),
}

/// Who is approving.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Approver {
    /// A qualified admin of the given tenant.
    TenantAdmin(TenantId),
    /// A qualified system admin.
    SystemAdmin,
}

/// The D49 relaxations: the only two cases where A2 may drop to A1.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Relaxable {
    /// Not a relaxable op.
    No,
    /// `network-range` create, relaxed by the system roster count.
    NetworkRangeCreate,
    /// A lone tenant admin adding a second admin, relaxed by the own roster count.
    AddSecondAdmin,
}

/// Signed-state inputs for one approval decision. Counts are of qualified admins
/// holding the op's scope (annex 9), taken from signed rosters.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Case {
    /// Class of the (type, op).
    pub class: OpClass,
    /// Scope of the row.
    pub row: RowScope,
    /// The approver under consideration.
    pub approver: Approver,
    /// Qualified system admins holding the scope.
    pub system_qualified: u32,
    /// Qualified admins of the row's tenant holding the scope (0 for system rows).
    pub tenant_qualified: u32,
    /// The `cross-tenant-two-person` switch is enabled (opt-out is an A2 disable).
    pub cross_tenant_switch_on: bool,
    /// Which D49 relaxation, if any, the op qualifies for.
    pub relaxable: Relaxable,
    /// `relaxed_after` of the system roster's `relax-marker`; `None` if no marker (never had two).
    pub system_relaxed_after: Option<Secs>,
    /// `relaxed_after` of the tenant roster's `relax-marker`; `None` if no marker (never had two).
    pub tenant_relaxed_after: Option<Secs>,
    /// Now.
    pub now: Secs,
}

/// What an approval needs: how many distinct approvers and from which pool.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Need {
    /// Distinct approvers required (1 or 2).
    pub approvers: u8,
    /// True when every approver must be a system admin.
    pub system_admins_only: bool,
}

/// Computes the approvers a change needs, or denies when the requirement cannot
/// be met by the current signed rosters (a deadlock, surfaced instead of hidden).
pub fn approvers_needed(c: &Case) -> Result<Need, Deny> {
    let mut need = Need {
        approvers: if c.class == OpClass::A2 { 2 } else { 1 },
        system_admins_only: matches!(c.row, RowScope::System),
    };
    let cross_tenant = matches!(
        (&c.approver, &c.row),
        (Approver::SystemAdmin, RowScope::Tenant(_))
    );
    if matches!((&c.approver, &c.row), (Approver::TenantAdmin(own), RowScope::Tenant(row)) if own != row)
    {
        return Err(Deny::new(
            Rule::Approval,
            "a tenant admin cannot approve another tenant's row",
        ));
    }
    if let (Approver::TenantAdmin(_), RowScope::System) = (&c.approver, &c.row) {
        return Err(Deny::new(
            Rule::Approval,
            "a system row needs system admins",
        ));
    }
    // D60: two system admins act in another tenant when the switch is on.
    // Always elevates to 2 system admins first so the 7-day cooling-off on
    // lone-system-admin relaxation applies to both A1 and A2 cross-tenant ops.
    if cross_tenant && c.cross_tenant_switch_on {
        need.approvers = 2;
        need.system_admins_only = true;
    }
    let system_cooled = c.system_relaxed_after.is_none_or(|t| c.now >= t);
    let tenant_cooled = c.tenant_relaxed_after.is_none_or(|t| c.now >= t);
    let lone_system = c.system_qualified < 2 && system_cooled;
    // A2 on a tenant row with fewer than two tenant admins needs two system admins.
    if c.class == OpClass::A2 && matches!(c.row, RowScope::Tenant(_)) && c.tenant_qualified < 2 {
        need.approvers = 2;
        need.system_admins_only = true;
    }
    if need.system_admins_only && need.approvers == 2 && lone_system {
        need.approvers = 1;
    }
    // D49: only the two named ops relax, only below two, only after the own roster's cooling-off.
    // D49(b) AddSecondAdmin applies only to a tenant's own admin on a tenant row, never cross-tenant.
    match c.relaxable {
        Relaxable::No => {}
        Relaxable::NetworkRangeCreate => {
            if matches!(c.row, RowScope::System) && c.system_qualified < 2 && system_cooled {
                need.approvers = 1;
                need.system_admins_only = true;
            }
        }
        Relaxable::AddSecondAdmin => {
            if !cross_tenant
                && matches!(c.row, RowScope::Tenant(_))
                && c.tenant_qualified < 2
                && tenant_cooled
            {
                need.approvers = 1;
                need.system_admins_only = false;
            }
        }
    }
    let pool = if need.system_admins_only {
        c.system_qualified
    } else {
        c.system_qualified
            .checked_add(c.tenant_qualified)
            .ok_or_else(|| Deny::new(Rule::Approval, "approver pool count overflow"))?
    };
    if u32::from(need.approvers) > pool {
        return Err(Deny::new(
            Rule::Approval,
            "required approvers exceed the qualified admins available",
        ));
    }
    Ok(need)
}
