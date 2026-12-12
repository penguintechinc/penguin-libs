//! Shared validation helpers for `rust-dataplane-tools-sdk` and its proc-macro crate.

pub(crate) const MAX_NAME_LEN: usize = 64;
pub(crate) const MAX_DESCRIPTION_BYTES: usize = 1024;
pub(crate) const MAX_CAPABILITIES: usize = 64;
pub(crate) const MAX_CAPABILITY_LEN: usize = 128;

pub(crate) fn valid_name(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    name.len() <= MAX_NAME_LEN
        && first.is_ascii_lowercase()
        && chars
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, '_' | '.' | '-'))
}

pub(crate) fn valid_version(version: &str) -> bool {
    let parts: Vec<&str> = version.split('.').collect();
    parts.len() == 3
        && parts.iter().all(|p| {
            !p.is_empty()
                && p.chars().all(|c| c.is_ascii_digit())
                && (p.len() == 1 || !p.starts_with('0'))
        })
}

pub(crate) fn valid_description(description: &str) -> bool {
    !description.trim().is_empty() && description.len() <= MAX_DESCRIPTION_BYTES
}

/// `ns:name`, one colon, at most 128 bytes.
/// `ns` is `[a-z][a-z0-9-]*`; `name` is `[a-z][a-z0-9._-]*`.
pub(crate) fn valid_capability(cap: &str) -> bool {
    if cap.len() > MAX_CAPABILITY_LEN {
        return false;
    }
    let mut halves = cap.split(':');
    let (Some(ns), Some(name), None) = (halves.next(), halves.next(), halves.next()) else {
        return false;
    };
    segment_ok(ns, false) && segment_ok(name, true)
}

fn segment_ok(seg: &str, allow_dot_underscore: bool) -> bool {
    let mut chars = seg.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    first.is_ascii_lowercase()
        && chars.all(|c| {
            c.is_ascii_lowercase()
                || c.is_ascii_digit()
                || c == '-'
                || (allow_dot_underscore && matches!(c, '.' | '_'))
        })
}
