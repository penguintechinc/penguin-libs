//! Wire and domain types for license validation and feature flags.

use std::collections::HashMap;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use time::OffsetDateTime;

/// License tiers, cumulative. `Free` is also spelled `community` by older
/// servers — both parse to `Tier::Free`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Tier {
    /// Core product, no license-gated functionality.
    Free,
    /// Adds whitelabelling, Google OAuth2 SSO.
    Professional,
    /// Adds SAML/OIDC SSO, audit/compliance, WaddleAI, advanced analytics.
    Enterprise,
}

impl Tier {
    /// Parses a server-supplied tier string; unknown values map to `Free`
    /// (fail-safe: never grant more than the server proved).
    pub fn parse(s: &str) -> Self {
        match s.trim().to_ascii_lowercase().as_str() {
            "professional" | "pro" => Tier::Professional,
            "enterprise" => Tier::Enterprise,
            _ => Tier::Free,
        }
    }
}

impl<'de> Deserialize<'de> for Tier {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        let s = String::deserialize(d)?;
        Ok(Tier::parse(&s))
    }
}

/// One licensed feature with its entitlement decision.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Feature {
    /// Feature identifier (bare name, e.g. `sso`, or `{product}.{name}`).
    pub name: String,
    /// Whether this license is entitled to the feature.
    pub entitled: bool,
    /// Licensed units: 0 = unlimited, -1 = not applicable.
    #[serde(default = "default_units")]
    pub units: i64,
    /// Human-readable description.
    #[serde(default)]
    pub description: String,
    /// Server-supplied metadata.
    #[serde(default)]
    pub metadata: serde_json::Value,
}

fn default_units() -> i64 {
    -1
}

/// Validated license state, as returned by `POST /api/v2/validate`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LicenseInfo {
    /// Whether the license validated successfully.
    #[serde(default = "default_true")]
    pub valid: bool,
    /// Customer display name.
    #[serde(default)]
    pub customer: String,
    /// Product this license applies to.
    #[serde(default)]
    pub product: String,
    /// Resolved tier.
    #[serde(default = "default_tier")]
    pub tier: Tier,
    /// Expiry timestamp.
    #[serde(default, with = "wire::option")]
    pub expires_at: Option<OffsetDateTime>,
    /// Issue timestamp.
    #[serde(default, with = "wire::option")]
    pub issued_at: Option<OffsetDateTime>,
    /// Per-feature entitlements.
    #[serde(default)]
    pub features: Vec<Feature>,
    /// Usage limits (product-specific shape).
    #[serde(default)]
    pub limits: serde_json::Value,
    /// Server metadata; `metadata.server_id` feeds keepalives.
    #[serde(default)]
    pub metadata: serde_json::Value,
    /// Optional server message (e.g. failure reason).
    #[serde(default)]
    pub message: Option<String>,
}

fn default_true() -> bool {
    true
}

fn default_tier() -> Tier {
    Tier::Free
}

impl LicenseInfo {
    /// The community/free fallback used when no license key is configured
    /// or the server is unreachable with nothing cached. Valid, but no
    /// gated feature is entitled.
    pub fn community_fallback(product: &str, message: Option<String>) -> Self {
        Self {
            valid: true,
            customer: "Community User".to_owned(),
            product: product.to_owned(),
            tier: Tier::Free,
            expires_at: None,
            issued_at: Some(OffsetDateTime::now_utc()),
            features: Vec::new(),
            limits: serde_json::Value::Null,
            metadata: serde_json::Value::Null,
            message: Some(message.unwrap_or_else(|| "Community tier (no license)".to_owned())),
        }
    }

    /// Server-assigned id used for keepalive reporting, if present.
    pub fn server_id(&self) -> Option<&str> {
        self.metadata.get("server_id").and_then(|v| v.as_str())
    }

    /// Whether the license is still usable at `now`, allowing `grace`
    /// beyond `expires_at`. A missing `expires_at` never expires.
    ///
    /// The grace window exists so a briefly unreachable license server
    /// cannot hard-cut a healthy customer at the moment of renewal; past
    /// it, entitlement fails closed.
    pub fn is_live_at(&self, now: OffsetDateTime, grace: Duration) -> bool {
        let Some(expires_at) = self.expires_at else {
            return true;
        };
        match time::Duration::try_from(grace)
            .ok()
            .and_then(|grace| expires_at.checked_add(grace))
        {
            Some(deadline) => now <= deadline,
            // Absurd grace value: fall back to strict expiry.
            None => now <= expires_at,
        }
    }

    /// Whether the license is still usable now, allowing `grace` beyond
    /// `expires_at`. See [`LicenseInfo::is_live_at`].
    pub fn is_live(&self, grace: Duration) -> bool {
        self.is_live_at(OffsetDateTime::now_utc(), grace)
    }

    /// Returns this license if it is still live, else the community
    /// fallback. Applied on every entitlement read so an expired license
    /// cannot keep granting gated features.
    pub fn enforce_expiry(&self, grace: Duration) -> Self {
        if self.is_live(grace) {
            self.clone()
        } else {
            Self::community_fallback(
                &self.product,
                Some("license expired beyond offline grace period".to_owned()),
            )
        }
    }

    /// Whether the named feature is entitled on this license. An invalid
    /// license entitles nothing.
    ///
    /// # Warning — this does NOT check expiry
    ///
    /// This is the raw per-feature lookup: it ignores `expires_at`, so it
    /// returns `true` for a long-expired license. It is only safe on a
    /// value already passed through [`LicenseInfo::enforce_expiry`] (the
    /// grace window lives in [`crate::LicenseConfig::offline_grace`]).
    ///
    /// **For gating decisions use
    /// [`crate::LicenseClient::check_feature`] instead** — it applies
    /// expiry enforcement, revocation state, and domain bypass for you.
    /// Reach for this method only when you are inspecting a
    /// [`LicenseInfo`] you obtained yourself and have already enforced.
    pub fn feature_entitled(&self, name: &str) -> bool {
        self.valid && self.features.iter().any(|f| f.name == name && f.entitled)
    }
}

/// One coherent view of license + flags, swapped atomically on refresh.
#[derive(Debug, Clone)]
pub struct Snapshot {
    /// Last successfully fetched license state.
    pub info: LicenseInfo,
    /// Last successfully fetched flag decisions (PostHog `/decide`).
    pub flags: HashMap<String, bool>,
    /// When this snapshot was fetched.
    pub fetched_at: OffsetDateTime,
}

/// RFC 3339 wire format for timestamps, byte-identical to the previous
/// chrono `DateTime<Utc>` serde output: always UTC with a `Z` suffix and the
/// fractional part omitted when zero, else 3, 6 or 9 digits.
mod wire {
    use serde::{Deserialize, Deserializer, Serialize, Serializer, de, ser};
    use time::format_description::well_known::Rfc3339;
    use time::{OffsetDateTime, UtcOffset};

    fn format(dt: OffsetDateTime) -> Result<String, time::error::Format> {
        let dt = dt.to_offset(UtcOffset::UTC);
        let nanos = dt.nanosecond();
        let digits = if nanos == 0 {
            0
        } else if nanos.is_multiple_of(1_000_000) {
            3
        } else if nanos.is_multiple_of(1_000) {
            6
        } else {
            9
        };
        let base = dt.replace_nanosecond(0).unwrap_or(dt).format(&Rfc3339)?;
        if digits == 0 {
            return Ok(base);
        }
        let frac = format!("{nanos:09}");
        // `base` is `YYYY-MM-DDTHH:MM:SSZ`; splice the fraction before `Z`.
        let secs = base.trim_end_matches('Z');
        Ok(format!("{secs}.{}Z", &frac[..digits]))
    }

    fn parse(raw: &str) -> Result<OffsetDateTime, time::error::Parse> {
        OffsetDateTime::parse(raw, &Rfc3339).map(|dt| dt.to_offset(UtcOffset::UTC))
    }

    /// `Option<OffsetDateTime>` as an optional RFC 3339 string.
    pub mod option {
        use super::*;

        /// Serializes `Some` as RFC 3339 and `None` as null.
        pub fn serialize<S: Serializer>(
            value: &Option<OffsetDateTime>,
            ser: S,
        ) -> Result<S::Ok, S::Error> {
            match value {
                Some(dt) => format(*dt).map_err(ser::Error::custom)?.serialize(ser),
                None => ser.serialize_none(),
            }
        }

        /// Deserializes an optional RFC 3339 string.
        pub fn deserialize<'de, D: Deserializer<'de>>(
            de: D,
        ) -> Result<Option<OffsetDateTime>, D::Error> {
            Option::<String>::deserialize(de)?
                .map(|raw| parse(&raw).map_err(de::Error::custom))
                .transpose()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tier_parsing_accepts_aliases_and_fails_safe() {
        assert_eq!(Tier::parse("community"), Tier::Free);
        assert_eq!(Tier::parse("free"), Tier::Free);
        assert_eq!(Tier::parse("Professional"), Tier::Professional);
        assert_eq!(Tier::parse("ENTERPRISE"), Tier::Enterprise);
        assert_eq!(Tier::parse("galactic"), Tier::Free);
    }

    #[test]
    fn tier_ordering_is_cumulative() {
        assert!(Tier::Enterprise > Tier::Professional);
        assert!(Tier::Professional > Tier::Free);
    }

    #[test]
    fn community_fallback_entitles_nothing() {
        let info = LicenseInfo::community_fallback("skauswatch", None);
        assert!(info.valid);
        assert_eq!(info.tier, Tier::Free);
        assert!(!info.feature_entitled("sso"));
    }

    fn licensed(expires_at: Option<OffsetDateTime>) -> LicenseInfo {
        LicenseInfo {
            valid: true,
            customer: "ACME".to_owned(),
            product: "skauswatch".to_owned(),
            tier: Tier::Enterprise,
            expires_at,
            issued_at: None,
            features: vec![Feature {
                name: "sso".to_owned(),
                entitled: true,
                units: -1,
                description: String::new(),
                metadata: serde_json::Value::Null,
            }],
            limits: serde_json::Value::Null,
            metadata: serde_json::Value::Null,
            message: None,
        }
    }

    /// Regression: `expires_at` used to be parsed and then ignored, so an
    /// expired license kept granting Enterprise features forever.
    #[test]
    fn expiry_is_enforced_past_the_grace_window() {
        let grace = Duration::from_secs(72 * 60 * 60);
        let now = OffsetDateTime::now_utc();
        let expired = licensed(Some(now - time::Duration::hours(100)));

        assert!(!expired.is_live(grace));
        let enforced = expired.enforce_expiry(grace);
        assert_eq!(enforced.tier, Tier::Free);
        assert!(!enforced.feature_entitled("sso"));
    }

    #[test]
    fn expiry_within_grace_still_entitles() {
        let grace = Duration::from_secs(72 * 60 * 60);
        let now = OffsetDateTime::now_utc();
        let just_expired = licensed(Some(now - time::Duration::hours(1)));

        assert!(just_expired.is_live(grace));
        assert!(just_expired.enforce_expiry(grace).feature_entitled("sso"));
    }

    #[test]
    fn live_license_and_never_expiring_license_are_entitled() {
        let grace = Duration::from_secs(0);
        let future = licensed(Some(OffsetDateTime::now_utc() + time::Duration::days(30)));
        assert!(future.is_live(grace));
        assert!(future.enforce_expiry(grace).feature_entitled("sso"));

        let perpetual = licensed(None);
        assert!(perpetual.is_live(grace));
        assert!(perpetual.enforce_expiry(grace).feature_entitled("sso"));
    }

    #[test]
    fn missing_valid_defaults_true_explicit_false_is_honored() {
        let missing: LicenseInfo = serde_json::from_str("{}").expect("deserialize");
        assert!(missing.valid);
        let json = r#"{"valid":false}"#;
        let explicit: LicenseInfo = serde_json::from_str(json).expect("deserialize");
        assert!(!explicit.valid);
    }

    #[test]
    fn invalid_license_entitles_nothing() {
        let mut info = licensed(None);
        info.valid = false;
        assert!(!info.feature_entitled("sso"));
    }

    #[test]
    fn feature_deserialize_without_units_uses_default() {
        let json = r#"{"name":"sso","entitled":true}"#;
        let feature: Feature = serde_json::from_str(json).expect("deserialize feature");
        assert_eq!(feature.name, "sso");
        assert!(feature.entitled);
        assert_eq!(feature.units, -1); // default_units() returns -1
    }

    #[test]
    fn license_info_deserialize_without_tier_uses_default() {
        let json = r#"{
            "valid":true,
            "customer":"ACME",
            "product":"test",
            "expires_at":null,
            "issued_at":null,
            "features":[],
            "limits":null,
            "metadata":null,
            "message":null
        }"#;
        let info: LicenseInfo = serde_json::from_str(json).expect("deserialize license info");
        assert_eq!(info.tier, Tier::Free); // default_tier() returns Tier::Free
        assert!(info.valid);
    }

    #[test]
    fn absurd_grace_value_falls_back_to_strict_expiry() {
        // time::Duration::try_from(std Duration) fails for durations with too
        // many seconds; that path must fall back to strict expiry.
        let absurd_grace = Duration::from_secs(u64::MAX);
        assert!(
            time::Duration::try_from(absurd_grace).is_err(),
            "Expected grace to exceed time limits"
        );
        // A grace that converts but overflows the timestamp range is also
        // strict expiry, never a panic.
        let overflow_grace = Duration::from_secs(u64::MAX / 2);

        let now = OffsetDateTime::now_utc();
        let just_expired = licensed(Some(now - time::Duration::hours(1)));
        // With absurd grace, is_live_at should fall back to strict expiry without grace
        assert!(!just_expired.is_live_at(now, absurd_grace));
        assert!(!just_expired.is_live_at(now, overflow_grace));
    }

    /// Wire format must match the previous chrono output byte for byte.
    #[test]
    fn timestamps_round_trip_in_chrono_compatible_rfc3339() {
        for (raw, expected) in [
            ("2027-01-01T00:00:00Z", "2027-01-01T00:00:00Z"),
            ("2027-01-01T00:00:00.5Z", "2027-01-01T00:00:00.500Z"),
            ("2027-01-01T00:00:00.123456Z", "2027-01-01T00:00:00.123456Z"),
            (
                "2027-01-01T00:00:00.123456789Z",
                "2027-01-01T00:00:00.123456789Z",
            ),
            ("2027-01-01T02:00:00+02:00", "2027-01-01T00:00:00Z"),
        ] {
            let json = format!(r#"{{"expires_at":"{raw}","issued_at":null}}"#);
            let info: LicenseInfo = serde_json::from_str(&json).expect("deserialize");
            let out = serde_json::to_value(&info).expect("serialize");
            assert_eq!(out["expires_at"], expected, "input {raw}");
            assert!(out["issued_at"].is_null());
        }
    }
}
