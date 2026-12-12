//! Scope, stage identity, and Valkey key builders for the Waddles spine.
//!
//! `waddles:t:{tenant}:c:{community|_tenant}` is the shared prefix every
//! spine key uses (spec §6.2); `community: None` always renders as the
//! literal `_tenant` segment so splitting any key on `:` yields the same
//! field count regardless of activation scope (spec §5.10).

use crate::error::SpineError;

/// The literal segment rendered for a tenant-wide (non-community-scoped)
/// activation, per spec §5.10 — `community: None` is never omitted.
pub const TENANT_WIDE_SEGMENT: &str = "_tenant";

/// Validates one Valkey key segment (`tenant`, `community`, `platform`,
/// `source_id`, `app_id`): must be non-empty, must not contain `:` (the
/// Valkey key delimiter — prevents key injection), and must not contain
/// control characters.
fn validate_segment(field: &str, value: &str) -> Result<(), SpineError> {
    if value.is_empty() {
        return Err(SpineError::Config(format!(
            "scope segment {field:?} must not be empty"
        )));
    }
    if value.contains(':') {
        return Err(SpineError::Config(format!(
            "scope segment {field:?} must not contain ':'"
        )));
    }
    if value.chars().any(char::is_control) {
        return Err(SpineError::Config(format!(
            "scope segment {field:?} must not contain control characters"
        )));
    }
    Ok(())
}

/// A (tenant, community) pair identifying the Valkey key namespace an
/// envelope or stream belongs to. `community: None` denotes a tenant-wide
/// activation and always renders as [`TENANT_WIDE_SEGMENT`] in keys.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Scope {
    /// The deployment's tenant slug (`RUNNER_TENANT_SLUG`).
    pub tenant: String,
    /// The community slug, or `None` for a tenant-wide activation.
    pub community: Option<String>,
}

impl Scope {
    /// Builds and validates a scope from a tenant slug and an optional
    /// community slug. Rejects empty strings, `:`, control characters, and
    /// `community == Some("_tenant")` (which would collide with
    /// [`TENANT_WIDE_SEGMENT`]).
    pub fn new(tenant: impl Into<String>, community: Option<String>) -> Result<Self, SpineError> {
        let scope = Self {
            tenant: tenant.into(),
            community,
        };
        scope.validate()?;
        Ok(scope)
    }

    /// Validates `self.tenant` and `self.community` against key-injection
    /// delimiters, empty values, control characters, and reserved
    /// [`TENANT_WIDE_SEGMENT`] collisions.
    pub fn validate(&self) -> Result<(), SpineError> {
        validate_segment("tenant", &self.tenant)?;
        if self.tenant == TENANT_WIDE_SEGMENT {
            return Err(SpineError::Config(format!(
                "scope segment \"tenant\" must not equal reserved {TENANT_WIDE_SEGMENT:?}"
            )));
        }
        if let Some(community) = &self.community {
            validate_segment("community", community)?;
            if community == TENANT_WIDE_SEGMENT {
                return Err(SpineError::Config(format!(
                    "scope segment \"community\" must not equal reserved {TENANT_WIDE_SEGMENT:?}"
                )));
            }
        }
        Ok(())
    }

    fn community_segment(&self) -> &str {
        self.community.as_deref().unwrap_or(TENANT_WIDE_SEGMENT)
    }

    fn base(&self) -> Result<String, SpineError> {
        self.validate()?;
        Ok(format!(
            "waddles:t:{}:c:{}",
            self.tenant,
            self.community_segment()
        ))
    }

    /// The per-ingest-source event stream key (spec §5.1):
    /// `{scope}:src:{platform}:{source_id}:events`.
    pub fn source_stream(&self, platform: &str, source_id: &str) -> Result<String, SpineError> {
        validate_segment("platform", platform)?;
        validate_segment("source_id", source_id)?;
        Ok(format!(
            "{}:src:{}:{}:events",
            self.base()?,
            platform,
            source_id
        ))
    }

    /// The per-bundle action stream key (spec §5.9): `{scope}:app:{app_id}:action`.
    pub fn action_stream(&self, app_id: &str) -> Result<String, SpineError> {
        validate_segment("app_id", app_id)?;
        Ok(format!("{}:app:{}:action", self.base()?, app_id))
    }

    /// The per-bundle config cache key (spec §6.2): `{scope}:app:{app_id}:cfg`.
    pub fn config_key(&self, app_id: &str) -> Result<String, SpineError> {
        validate_segment("app_id", app_id)?;
        Ok(format!("{}:app:{}:cfg", self.base()?, app_id))
    }

    /// The per-bundle state hash key (spec §6.2): `{scope}:app:{app_id}:state`.
    pub fn state_key(&self, app_id: &str) -> Result<String, SpineError> {
        validate_segment("app_id", app_id)?;
        Ok(format!("{}:app:{}:state", self.base()?, app_id))
    }
}

/// Which of the two stream-consuming stages a [`crate::SpineClient`]/
/// [`crate::GroupReader`] belongs to. Ingest only ever writes (via
/// [`Scope::source_stream`] + `SpineClient::append`) and never consumes, so
/// it has no variant here (spec §5.2, §5.9).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Stage {
    /// `svc-process`: reads granted ingest-source streams.
    Process,
    /// `svc-action`: reads its own per-bundle action stream.
    Action,
}

impl Stage {
    /// The lowercase wire/key form (`"process"`/`"action"`), used to build
    /// the `waddles:dlq:{stage}` key and the `StageEnvelope.stage` field.
    pub fn as_str(&self) -> &'static str {
        match self {
            Stage::Process => "process",
            Stage::Action => "action",
        }
    }

    /// Parses a `StageEnvelope.stage` string into a `Stage`. Only
    /// `"process"`/`"action"` are accepted — `"ingest"` is a valid envelope
    /// stage but never reaches this crate's DLQ path (ingest never
    /// consumes), so it is deliberately rejected here rather than modeled.
    pub fn parse(s: &str) -> Result<Self, crate::SpineError> {
        match s {
            "process" => Ok(Stage::Process),
            "action" => Ok(Stage::Action),
            other => Err(crate::SpineError::Config(format!(
                "unsupported stage for spine DLQ routing: {other:?} (expected \"process\" or \"action\")"
            ))),
        }
    }
}

impl std::fmt::Display for Stage {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.as_str())
    }
}

/// The dead-letter stream key for one stage (spec §5.5): `waddles:dlq:{stage}`.
/// Wired up by [`crate::SpineClient::dead_letter`]/`dead_letter_raw`.
pub fn dlq_key(stage: Stage) -> String {
    format!("waddles:dlq:{}", stage.as_str())
}

/// Recovers `(tenant, community)` from any well-formed spine key of the
/// shape `waddles:t:{tenant}:c:{community}:...`, returning `None` if the
/// key does not start with that prefix. Used when an entry's envelope JSON
/// fails to parse (spec §5.5 `envelope_invalid`): tenant/community for the
/// resulting DLQ record must still come from the key, never from the
/// unparsed payload (spec §3.3, §11.8).
pub fn parse_scope_from_key(key: &str) -> Option<(String, Option<String>)> {
    let rest = key.strip_prefix("waddles:t:")?;
    let (tenant, rest) = rest.split_once(":c:")?;
    let community_segment = rest.split(':').next()?;
    if tenant.is_empty() || community_segment.is_empty() {
        return None;
    }
    let community = if community_segment == TENANT_WIDE_SEGMENT {
        None
    } else {
        Some(community_segment.to_string())
    };
    Some((tenant.to_string(), community))
}

#[cfg(test)]
mod tests {
    #![allow(clippy::unwrap_used)]
    use super::*;
    use rstest::rstest;

    #[rstest]
    #[case("acme", Some("main".to_string()), "twitch", "tw-channelA",
        "waddles:t:acme:c:main:src:twitch:tw-channelA:events")]
    #[case(
        "acme",
        None,
        "twitch",
        "tw-channelA",
        "waddles:t:acme:c:_tenant:src:twitch:tw-channelA:events"
    )]
    #[case("global", Some("forums".to_string()), "discord", "dg-guildX",
        "waddles:t:global:c:forums:src:discord:dg-guildX:events")]
    fn source_stream_matches_spec_shape(
        #[case] tenant: &str,
        #[case] community: Option<String>,
        #[case] platform: &str,
        #[case] source_id: &str,
        #[case] expected: &str,
    ) {
        let scope = Scope::new(tenant, community).unwrap();
        assert_eq!(scope.source_stream(platform, source_id).unwrap(), expected);
    }

    #[rstest]
    #[case("acme", Some("main".to_string()), "penguintechinc.waddles.commands",
        "waddles:t:acme:c:main:app:penguintechinc.waddles.commands:action",
        "waddles:t:acme:c:main:app:penguintechinc.waddles.commands:cfg",
        "waddles:t:acme:c:main:app:penguintechinc.waddles.commands:state")]
    #[case(
        "global",
        None,
        "penguintechinc.waddles.commands",
        "waddles:t:global:c:_tenant:app:penguintechinc.waddles.commands:action",
        "waddles:t:global:c:_tenant:app:penguintechinc.waddles.commands:cfg",
        "waddles:t:global:c:_tenant:app:penguintechinc.waddles.commands:state"
    )]
    fn app_keys_match_spec_shape(
        #[case] tenant: &str,
        #[case] community: Option<String>,
        #[case] app_id: &str,
        #[case] expected_action: &str,
        #[case] expected_cfg: &str,
        #[case] expected_state: &str,
    ) {
        let scope = Scope::new(tenant, community).unwrap();
        assert_eq!(scope.action_stream(app_id).unwrap(), expected_action);
        assert_eq!(scope.config_key(app_id).unwrap(), expected_cfg);
        assert_eq!(scope.state_key(app_id).unwrap(), expected_state);
    }

    #[test]
    fn scope_rejects_invalid_tenant_and_community_segments() {
        for bad in ["", "a:b", "a\nb", "a\0b", "_tenant"] {
            assert!(Scope::new(bad, None).is_err(), "tenant={bad:?}");
            assert!(
                Scope::new("acme", Some(bad.to_string())).is_err(),
                "community={bad:?}"
            );
        }
    }

    #[test]
    fn scope_key_builders_reject_invalid_segments() {
        let scope = Scope::new("acme", Some("main".to_string())).unwrap();
        for bad in ["", "a:b", "a\rb", "a\x07b"] {
            assert!(
                scope.source_stream(bad, "src1").is_err(),
                "bad platform={bad:?}"
            );
            assert!(
                scope.source_stream("twitch", bad).is_err(),
                "source_id={bad:?}"
            );
            assert!(scope.action_stream(bad).is_err(), "action app_id={bad:?}");
            assert!(scope.config_key(bad).is_err(), "config app_id={bad:?}");
            assert!(scope.state_key(bad).is_err(), "state app_id={bad:?}");
        }
        // Mutated struct fields are still caught at key-build time.
        let mutated = Scope {
            tenant: "acme:injected".to_string(),
            community: None,
        };
        assert!(mutated.source_stream("twitch", "ch1").is_err());
    }

    #[test]
    fn stage_round_trips_through_as_str_and_parse() {
        assert_eq!(Stage::parse("process").unwrap().as_str(), "process");
        assert_eq!(Stage::parse("action").unwrap().as_str(), "action");
        assert!(Stage::parse("ingest").is_err());
        assert!(Stage::parse("bogus").is_err());
    }

    #[test]
    fn dlq_key_matches_spec_shape() {
        assert_eq!(dlq_key(Stage::Process), "waddles:dlq:process");
        assert_eq!(dlq_key(Stage::Action), "waddles:dlq:action");
    }

    #[rstest]
    #[case("waddles:t:acme:c:main:src:twitch:tw-channelA:events", Some(("acme".to_string(), Some("main".to_string()))))]
    #[case("waddles:t:global:c:_tenant:app:penguintechinc.waddles.commands:action", Some(("global".to_string(), None)))]
    #[case("not-a-spine-key", None)]
    #[case("waddles:dlq:process", None)]
    fn parse_scope_from_key_recovers_tenant_and_community(
        #[case] key: &str,
        #[case] expected: Option<(String, Option<String>)>,
    ) {
        assert_eq!(parse_scope_from_key(key), expected);
    }
}
