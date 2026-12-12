use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use crate::validation::{
    valid_capability, valid_description, valid_name, valid_version, MAX_CAPABILITIES,
};

/// Side-effect class. Drives idempotency and approval policy in the host.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Effect {
    /// No observable side effects.
    Read,
    /// Mutates state; hosts require an idempotency key.
    Write,
    /// Irreversible mutation; hosts may require approval.
    Destructive,
}

impl Effect {
    /// The lowercase wire name, identical to the WIT enum case.
    pub fn as_str(self) -> &'static str {
        match self {
            Effect::Read => "read",
            Effect::Write => "write",
            Effect::Destructive => "destructive",
        }
    }
}

/// Why a [`ToolDescriptor`] was rejected.
#[derive(Debug, thiserror::Error, PartialEq, Eq)]
pub enum DescriptorError {
    /// Name does not match `[a-z][a-z0-9_.-]{0,63}`.
    #[error("invalid tool name {0:?}: must match [a-z][a-z0-9_.-]{{0,63}}")]
    InvalidName(String),
    /// Version is not a plain `major.minor.patch` triple.
    #[error("invalid tool version {0:?}: must be major.minor.patch")]
    InvalidVersion(String),
    /// Capability id is not a namespaced `ns:name` within 128 bytes.
    #[error("invalid capability id {0:?}: must be a namespaced ns:name (<= 128 bytes)")]
    InvalidCapability(String),
    /// Too many capabilities declared.
    #[error("too many capabilities ({0}); maximum is {MAX_CAPABILITIES}")]
    TooManyCapabilities(usize),
    /// The same capability id was listed twice.
    #[error("duplicate capability id {0:?}")]
    DuplicateCapability(String),
    /// Description is empty, whitespace-only, or longer than 1024 bytes.
    #[error("description must be 1..=1024 non-whitespace bytes")]
    InvalidDescription,
    /// A schema string is not a valid JSON object within `MAX_PAYLOAD_BYTES`.
    #[error("{0} schema is not a valid JSON object within size and depth limits")]
    InvalidSchema(&'static str),
    /// Schema nesting exceeds the maximum recursion depth.
    #[error("schema nesting exceeds maximum depth of {0}")]
    SchemaTooDeep(usize),
    /// Schema generation failed.
    #[error("schema serialization failed: {0}")]
    Serialization(String),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawToolDescriptor {
    name: String,
    version: String,
    description: String,
    input_schema: String,
    output_schema: String,
    effect: Effect,
    capabilities: Vec<String>,
}

/// A tool's identity, contract, and requirements. Mirrors the WIT
/// `tool-descriptor` record and is a valid MCP tool definition source.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(try_from = "RawToolDescriptor")]
pub struct ToolDescriptor {
    /// Unique within a module.
    pub name: String,
    /// Semver of the tool contract.
    pub version: String,
    /// Human-readable summary.
    pub description: String,
    /// JSON Schema 2020-12 for the arguments, canonical JSON.
    pub input_schema: String,
    /// JSON Schema 2020-12 for the result, canonical JSON.
    pub output_schema: String,
    /// Side-effect class.
    pub effect: Effect,
    /// Required capability ids, e.g. `penguin:http`.
    pub capabilities: Vec<String>,
}

impl TryFrom<RawToolDescriptor> for ToolDescriptor {
    type Error = DescriptorError;

    fn try_from(raw: RawToolDescriptor) -> Result<Self, Self::Error> {
        let caps: Vec<&str> = raw.capabilities.iter().map(String::as_str).collect();
        Self::new(
            &raw.name,
            &raw.version,
            &raw.description,
            raw.input_schema,
            raw.output_schema,
            raw.effect,
            &caps,
        )
    }
}

impl ToolDescriptor {
    /// Validates every field and builds a descriptor.
    pub fn new(
        name: &str,
        version: &str,
        description: &str,
        input_schema: String,
        output_schema: String,
        effect: Effect,
        capabilities: &[&str],
    ) -> Result<Self, DescriptorError> {
        if !valid_name(name) {
            return Err(DescriptorError::InvalidName(name.to_string()));
        }
        if !valid_version(version) {
            return Err(DescriptorError::InvalidVersion(version.to_string()));
        }
        if !valid_description(description) {
            return Err(DescriptorError::InvalidDescription);
        }
        let input_schema = validate_and_canonicalize_schema(&input_schema, "input")?;
        let output_schema = validate_and_canonicalize_schema(&output_schema, "output")?;
        if capabilities.len() > MAX_CAPABILITIES {
            return Err(DescriptorError::TooManyCapabilities(capabilities.len()));
        }
        let mut seen: HashSet<&str> = HashSet::with_capacity(capabilities.len());
        for cap in capabilities {
            if !valid_capability(cap) {
                return Err(DescriptorError::InvalidCapability((*cap).to_string()));
            }
            if !seen.insert(*cap) {
                return Err(DescriptorError::DuplicateCapability((*cap).to_string()));
            }
        }
        Ok(Self {
            name: name.to_string(),
            version: version.to_string(),
            description: description.to_string(),
            input_schema,
            output_schema,
            effect,
            capabilities: capabilities.iter().map(|c| (*c).to_string()).collect(),
        })
    }
}

fn validate_and_canonicalize_schema(
    raw: &str,
    which: &'static str,
) -> Result<String, DescriptorError> {
    if raw.len() > crate::MAX_PAYLOAD_BYTES {
        return Err(DescriptorError::InvalidSchema(which));
    }
    let value: serde_json::Value =
        serde_json::from_str(raw).map_err(|_| DescriptorError::InvalidSchema(which))?;
    if !value.is_object() {
        return Err(DescriptorError::InvalidSchema(which));
    }
    let canonical =
        crate::canonical_json(&value).map_err(|_| DescriptorError::InvalidSchema(which))?;
    if canonical.len() > crate::MAX_PAYLOAD_BYTES {
        return Err(DescriptorError::InvalidSchema(which));
    }
    Ok(canonical)
}
