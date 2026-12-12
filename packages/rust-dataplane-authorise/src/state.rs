//! The signed-state rows the table reads (annex 3.2). Rows here are already
//! verified (wrapped in `Verified<SignedState>` by the caller); the table never
//! mutates them. PostHog and env enablement have no representation here on purpose
//! (D59): the table can only see signed rows.

use std::collections::{BTreeMap, BTreeSet};

use crate::ids::*;

/// Whether a bundle (or source, subscriber) is app-class or service-class.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Class {
    /// Tenant-installed application bundle.
    App,
    /// Platform service bundle (global service grants, tenant-wide integrations).
    Service,
}

/// The platform stores a manifest may declare in its `stores` field.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Store {
    /// The `stream` store.
    Stream,
    /// The `cache` store.
    Cache,
}

/// An active or inactive signed `bundle-version` (id plus digest identify it).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BundleVersion {
    /// Bundle id.
    pub id: BundleId,
    /// Digest of the bundle bytes.
    pub digest: Digest,
    /// Version is the active one.
    pub active: bool,
    /// A `deny` row names this digest.
    pub denied: bool,
    /// App or service class (the signed `bundle-version` kind).
    pub class: Class,
    /// The single pod type that hosts the bundle.
    pub pod_type: PodType,
    /// Manifest `dangerous` flag.
    pub dangerous: bool,
    /// Manifest `stores` field.
    pub stores: BTreeSet<Store>,
}

/// How a tool is delivered. A global tool is always sync and non-write, so the
/// illegal combinations (global plus async, global plus writes) cannot be built.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ToolKind {
    /// `tenant_scoped` true.
    Tenant {
        /// Sync or async delivery.
        delivery: Delivery,
        /// Whether the tool writes.
        writes: bool,
    },
    /// `tenant_scoped` false: sync, non-write, no tenant key (annex 4.2).
    Global,
}

/// Delivery mode of a tool.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Delivery {
    /// Sync cross-pod call (R5).
    Sync,
    /// Async stream entry (R4).
    Async,
}

/// Kind of origin a chain is rooted in.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum OriginKind {
    /// `origin+jwt` kind `user`.
    User,
    /// `origin+jwt` kind `event`.
    Event,
    /// A timer tick.
    Timer,
}

/// A catalogue `tool` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ToolRow {
    /// Tool id.
    pub id: ToolId,
    /// Hosting bundle.
    pub bundle: BundleId,
    /// Tenant-scoped or global, with delivery.
    pub kind: ToolKind,
    /// `returns_pii` flag.
    pub returns_pii: bool,
    /// Origin kinds the tool accepts.
    pub origin_kinds: BTreeSet<OriginKind>,
    /// `max_queue_age` seconds.
    pub max_queue_age: Secs,
    /// The permission the tool demands. Absent from annex 3.2's column list
    /// (AMBIGUITY-1): `None` means no grant can ever satisfy EQ6.
    pub required_scope: Option<RequiredScope>,
    /// Row active (not disabled).
    pub active: bool,
}

/// Tenant selector of a grant or subscription: one tenant, or `*` (service class only).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TenantSel {
    /// One tenant.
    One(TenantId),
    /// The `*` wildcard of a global service grant.
    Any,
}

/// A `grant` row of kind `tool.call`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GrantRow {
    /// Tenant or `*`.
    pub tenant: TenantSel,
    /// Grant team (`None` is the empty team).
    pub team: Option<TeamId>,
    /// Caller bundle id.
    pub caller: BundleId,
    /// Digest of the approved caller version (the approval binds `bundle_digest`).
    pub bundle_digest: Digest,
    /// Tool called.
    pub tool: ToolId,
    /// The permission the grant names.
    pub required_scope: RequiredScope,
    /// Row active (not revoked).
    pub active: bool,
    /// Optional expiry instant; `None` means the grant does not expire.
    pub expires_at: Option<Secs>,
}

/// An `app-install` row per (tenant, team).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AppInstall {
    /// Tenant.
    pub tenant: TenantId,
    /// Team.
    pub team: Option<TeamId>,
    /// Installed app.
    pub app: BundleId,
    /// Not revoked.
    pub active: bool,
}

/// An origin `source` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SourceRow {
    /// Source id.
    pub src: SrcId,
    /// App the source belongs to, for user origins (AMBIGUITY-12).
    pub app: Option<BundleId>,
    /// Source class.
    pub class: Class,
}

/// An inbound `integration` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Integration {
    /// Tenant.
    pub tenant: TenantId,
    /// Source.
    pub src: SrcId,
    /// Team, `None` for tenant-wide.
    pub team: Option<TeamId>,
    /// Pod types events are delivered to.
    pub deliver_to: BTreeSet<PodType>,
    /// Not revoked.
    pub active: bool,
}

/// A `subscription` row: a bundle subscribes to a source.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Subscription {
    /// Tenant or `*`.
    pub tenant: TenantSel,
    /// Subscribing bundle.
    pub bundle: BundleId,
    /// Source subscribed to.
    pub src: SrcId,
    /// Class recorded on the subscription.
    pub class: Class,
    /// Not revoked.
    pub active: bool,
}

/// A `schedule` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Schedule {
    /// Tenant.
    pub tenant: TenantId,
    /// Schedule id.
    pub id: ScheduleId,
    /// App the schedule fires.
    pub app: BundleId,
    /// Team the schedule belongs to.
    pub team: Option<TeamId>,
}

/// UTC cron spec, one allowed-value list per field; an empty list means any value.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CronSpec {
    /// Minutes 0-59.
    pub minute: Vec<u32>,
    /// Hours 0-23.
    pub hour: Vec<u32>,
    /// Day of month 1-31.
    pub dom: Vec<u32>,
    /// Month 1-12.
    pub month: Vec<u32>,
    /// Day of week 0-6, Sunday = 0.
    pub dow: Vec<u32>,
}

/// Timer cadence of a window (note 01 6.5): the schedule's own anchor or cron, never `valid_from`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Cadence {
    /// Fixed interval: ticks at `anchor + k * interval_s`.
    Interval {
        /// The schedule's own anchor instant.
        anchor: Secs,
        /// Seconds between ticks (0 matches nothing).
        interval_s: Secs,
    },
    /// UTC cron, minute resolution.
    Cron(CronSpec),
}

impl Cadence {
    /// The shared `is_tick` predicate: whether `tick` lies on this cadence.
    pub fn is_tick(&self, tick: Secs) -> bool {
        match self {
            Cadence::Interval { anchor, interval_s } => {
                if *interval_s <= 0 {
                    return false;
                }
                let Some(diff) = tick.checked_sub(*anchor) else {
                    return false;
                };
                diff.rem_euclid(*interval_s) == 0
            }
            Cadence::Cron(c) => {
                if tick.rem_euclid(60) != 0 {
                    return false;
                }
                let days = tick.div_euclid(86_400);
                let mins = tick.rem_euclid(86_400) / 60;
                let Some((month, dom)) = civil_month_day(days) else {
                    return false;
                };
                let Some(days_plus_4) = days.checked_add(4) else {
                    return false;
                };
                let dow = days_plus_4.rem_euclid(7) as u32;
                let ok = |set: &[u32], v: u32| set.is_empty() || set.contains(&v);
                ok(&c.minute, (mins % 60) as u32)
                    && ok(&c.hour, (mins / 60) as u32)
                    && ok(&c.dom, dom)
                    && ok(&c.month, month)
                    && ok(&c.dow, dow)
            }
        }
    }
}

/// Month (1-12) and day of month for days since the Unix epoch (proleptic Gregorian).
fn civil_month_day(days: i64) -> Option<(u32, u32)> {
    let z = days.checked_add(719_468)?;
    let _era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let dom = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let month = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    Some((month, dom))
}

/// A signed `timer-window` row.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TimerWindow {
    /// Schedule the window covers.
    pub schedule: ScheduleId,
    /// Tenant of the window.
    pub tenant: TenantId,
    /// Pod type that runs the ticks.
    pub pod_type: PodType,
    /// Cadence (note 01 6.5): a fixed interval from its own `anchor`, or a UTC cron spec.
    pub cadence: Cadence,
    /// Window start.
    pub valid_from: Secs,
    /// Window end.
    pub valid_until: Secs,
    /// The signer committed a `retired` version.
    pub retired: bool,
}

/// An `entitlement` row: a pod type may hold scopes for a tenant.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Entitlement {
    /// Pod type.
    pub pod_type: PodType,
    /// Tenant.
    pub tenant: TenantId,
    /// Scopes the pod type may hold.
    pub scopes: BTreeSet<ScopeName>,
    /// Scopes flagged `hook` (AMBIGUITY-11: per scope, annex says "flag").
    pub hook_scopes: BTreeSet<ScopeName>,
    /// Suspended and not resumed.
    pub suspended: bool,
}

/// Kind of a `job` row; also the purpose a requester names.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JobKind {
    /// Export.
    Export,
    /// Replay.
    Replay,
    /// Data key rotation.
    RotateDek,
    /// Key-encryption-key rotation.
    RotateKek,
}

/// Active or cancelled signed row.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RowStatus {
    /// In force.
    Active,
    /// Cancelled.
    Cancelled,
}

/// A signed `job` row (R7).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct JobRow {
    /// Job id.
    pub id: JobId,
    /// Tenant.
    pub tenant: TenantId,
    /// Kind.
    pub kind: JobKind,
    /// Scopes the job covers.
    pub scopes: BTreeSet<ScopeName>,
    /// Subjects covered.
    pub subjects: Vec<SubjectId>,
    /// Entry digests covered.
    pub entry_digests: Vec<Digest>,
    /// Epoch the row was signed in.
    pub epoch: u64,
    /// Earliest execution.
    pub not_before: Secs,
    /// Latest execution.
    pub not_after: Secs,
    /// Status.
    pub status: RowStatus,
}

/// A signed `erase-scheduled` row (R8).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EraseRow {
    /// Row id.
    pub id: JobId,
    /// Tenant.
    pub tenant: TenantId,
    /// Scopes erased.
    pub scopes: BTreeSet<ScopeName>,
    /// Subjects erased.
    pub subjects: Vec<SubjectId>,
    /// Epoch the row was signed in.
    pub epoch: u64,
    /// Earliest execution.
    pub not_before: Secs,
    /// Mandatory latest execution.
    pub not_after: Secs,
    /// Status.
    pub status: RowStatus,
}

/// Read freshness of the verified state (annex 5, annex 4.2 R8 "state FRESH").
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Freshness {
    /// A head verified within the replica-lag tolerance.
    Fresh,
    /// No head; `head_age` seconds since the newest verified head `iat`.
    Quiet {
        /// Seconds since the newest verified head `iat`.
        head_age: Secs,
    },
    /// Valkey unreachable; seconds since the last verified read and since the newest head `iat`.
    Blind {
        /// Seconds since the last verified read.
        read_age: Secs,
        /// Seconds since the newest verified head `iat` (D45 1h cap).
        head_age: Secs,
    },
    /// Head withheld (possible fork); seconds since the last verified read and newest head `iat`.
    Withheld {
        /// Seconds since the last verified read.
        read_age: Secs,
        /// Seconds since the newest verified head `iat` (D45 1h cap).
        head_age: Secs,
    },
}

/// The signed state the table reads, plus constants that are env-configurable (annex 5).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SignedState {
    /// Epoch of the verified head.
    pub head_epoch: u64,
    /// Tenants and whether each is active.
    pub tenants: BTreeMap<TenantId, bool>,
    /// Bundle versions.
    pub bundles: Vec<BundleVersion>,
    /// Tools.
    pub tools: Vec<ToolRow>,
    /// Signed enablement rows: bundle to enabled flag.
    pub enablement: BTreeMap<BundleId, bool>,
    /// Bundles the signed default `enablement-manifest` enables.
    pub manifest_default: BTreeSet<BundleId>,
    /// Grants.
    pub grants: Vec<GrantRow>,
    /// App installs.
    pub installs: Vec<AppInstall>,
    /// Sources.
    pub sources: Vec<SourceRow>,
    /// Integrations.
    pub integrations: Vec<Integration>,
    /// Subscriptions.
    pub subscriptions: Vec<Subscription>,
    /// Schedules.
    pub schedules: Vec<Schedule>,
    /// Timer windows.
    pub windows: Vec<TimerWindow>,
    /// Entitlements.
    pub entitlements: Vec<Entitlement>,
    /// Jobs.
    pub jobs: Vec<JobRow>,
    /// Erase rows.
    pub erasures: Vec<EraseRow>,
    /// Denied leaf or class `kid`s (union of `deny` rows and `root-deny`).
    pub denied_kids: BTreeSet<Kid>,
    /// Erase cancel window from `approval-policy` (default 24 h).
    pub erase_cancel_window: Secs,
    /// Window retention (default 3,700 s).
    pub window_retention: Secs,
}

impl SignedState {
    /// An empty state at `head_epoch` with the annex 5 defaults, for builders and tests.
    /// Defaults match annex 5 so tests start from a known baseline.
    pub fn empty(head_epoch: u64) -> Self {
        Self {
            head_epoch,
            tenants: BTreeMap::new(),
            bundles: Vec::new(),
            tools: Vec::new(),
            enablement: BTreeMap::new(),
            manifest_default: BTreeSet::new(),
            grants: Vec::new(),
            installs: Vec::new(),
            sources: Vec::new(),
            integrations: Vec::new(),
            subscriptions: Vec::new(),
            schedules: Vec::new(),
            windows: Vec::new(),
            entitlements: Vec::new(),
            jobs: Vec::new(),
            erasures: Vec::new(),
            denied_kids: BTreeSet::new(),
            erase_cancel_window: 24 * 3600,
            window_retention: 3700,
        }
    }

    /// Returns true when the tenant exists and is active.
    /// A missing tenant is treated as inactive (fail closed).
    pub fn tenant_active(&self, t: &TenantId) -> bool {
        self.tenants.get(t).copied().unwrap_or(false)
    }

    /// The active, undenied bundle version with this id, if any.
    /// Returns only the active, undenied version, so a denied digest never authorises.
    pub fn live_bundle(&self, id: &BundleId) -> Option<&BundleVersion> {
        self.bundles
            .iter()
            .find(|b| &b.id == id && b.active && !b.denied)
    }

    /// The tool row by id.
    /// Returns the row regardless of `active`; callers check that themselves (EQ4).
    pub fn tool(&self, id: &ToolId) -> Option<&ToolRow> {
        self.tools.iter().find(|t| &t.id == id)
    }

    /// Enablement by signed rows only (D15 as amended by D59): an explicit signed
    /// row wins, else the signed default manifest decides.
    pub fn signed_enabled(&self, b: &BundleId) -> bool {
        match self.enablement.get(b) {
            Some(flag) => *flag,
            None => self.manifest_default.contains(b),
        }
    }

    /// The active `app-install` for (tenant, team, app).
    /// Team equality is part of the key, so an install in another team does not count (EQ2).
    pub fn install_active(&self, t: &TenantId, team: &Option<TeamId>, app: &BundleId) -> bool {
        self.installs
            .iter()
            .any(|i| i.active && &i.tenant == t && &i.team == team && &i.app == app)
    }
}
