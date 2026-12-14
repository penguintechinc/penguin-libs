//! Newtypes for the identifiers the table compares. Each is validated once at
//! construction so the table logic never handles an unvalidated string.

use std::fmt;

/// Error returned when an identifier string breaks the annex 7 charset rule.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IdError(pub &'static str);

impl fmt::Display for IdError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "invalid identifier: {}", self.0)
    }
}

impl std::error::Error for IdError {}

fn validate(s: &str) -> Result<(), IdError> {
    if s.is_empty() {
        return Err(IdError("empty"));
    }
    if s.len() > 128 {
        return Err(IdError("too long"));
    }
    if !s
        .bytes()
        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err(IdError("charset is [a-z0-9-]"));
    }
    Ok(())
}

fn validate_loose(s: &str) -> Result<(), IdError> {
    if s.is_empty() || s.len() > 256 {
        return Err(IdError("empty or too long"));
    }
    if !s.bytes().all(|b| b.is_ascii_graphic()) {
        return Err(IdError("printable ASCII without spaces only"));
    }
    Ok(())
}

macro_rules! id_newtype {
    ($(#[$m:meta])* $name:ident) => {
        id_newtype!(@build $(#[$m])* $name, validate);
    };
    ($(#[$m:meta])* loose $name:ident) => {
        id_newtype!(@build $(#[$m])* $name, validate_loose);
    };
    (@build $(#[$m:meta])* $name:ident, $v:ident) => {
        $(#[$m])*
        #[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
        pub struct $name(String);

        impl $name {
            /// Validates the charset and wraps the string.
            /// Invalid input is rejected here so the table never compares an unvalidated string.
            pub fn new(s: &str) -> Result<Self, IdError> {
                $v(s)?;
                Ok(Self(s.to_owned()))
            }

            /// Returns the identifier text.
            /// The text is only for logs and tests; comparisons use the newtype.
            pub fn as_str(&self) -> &str {
                &self.0
            }
        }
    };
}

id_newtype!(
    /// A tenant. Never a name: the table compares tenants by this identifier only.
    TenantId
);
id_newtype!(
    /// A team (or OU) inside a tenant. "Empty team" is `Option::None`, never an empty string.
    TeamId
);
id_newtype!(
    /// A pod type taken from a verified SPIFFE ID or leaf cert (annex 7), never from a claim.
    PodType
);
id_newtype!(
    /// A catalogue tool identifier (annex 3.2 `tool`).
    ToolId
);
id_newtype!(
    /// A bundle identifier. A bundle is hosted by exactly one pod type per signed `bundle-version`.
    BundleId
);
id_newtype!(
    /// An origin source identifier (annex 3.2 `source`, `src` claim).
    SrcId
);
id_newtype!(
    /// A timer schedule identifier (annex 3.2 `schedule`).
    ScheduleId
);
id_newtype!(
    /// A permission string such as a grant's `required_scope` or an entry of a user token's `scopes[]`.
    loose RequiredScope
);
id_newtype!(
    /// A token `jti` or call-proof nonce, the unit of replay accounting.
    loose Jti
);
id_newtype!(
    /// A key identifier, compared against `root-deny` and the deny rows.
    loose Kid
);
id_newtype!(
    /// A signed job or erase row identifier.
    JobId
);
id_newtype!(
    /// A data subject identifier (a UUID, never PII; critical-rules PII tokenization).
    SubjectId
);

/// Seconds since the Unix epoch. Signed so skew arithmetic cannot underflow.
/// Signed so that skew arithmetic around zero cannot underflow.
pub type Secs = i64;

/// A SHA-512 digest value. The crate never hashes: digests are computed by the
/// caller's crypto layer and only compared here.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Digest(pub [u8; 64]);

impl Digest {
    /// Builds a digest from 64 raw bytes.
    /// The crate only compares digests; hashing stays in the caller's crypto layer.
    pub fn new(bytes: [u8; 64]) -> Self {
        Self(bytes)
    }
}

/// The scope an authorisation can grant. `Stream` and `Cache` are the platform
/// stores, broker-mediated and never a raw permission (D55).
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum ScopeName {
    /// The data scope of one bundle.
    Bundle(BundleId),
    /// The platform stream store.
    Stream,
    /// The platform cache store.
    Cache,
}
