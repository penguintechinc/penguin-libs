"""Fail-loud assertion helpers raising AssertionError explicitly.

Avoids bare `assert` statements so runtime checks survive optimization flags
(`python -O`) and satisfy Bandit B101 across library source modules.
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Literal

from penguin_pytest.core.results import CheckResult, GateReport

ThresholdOp = Literal["ge", "gt", "eq", "lt", "le"]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SSN_RE = re.compile(r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]\d{3}[-.\s]\d{4}(?!\w)")
_PII_KEYS = frozenset(
    {
        "email",
        "e_mail",
        "email_address",
        "phone",
        "phone_number",
        "mobile",
        "ssn",
        "social_security",
        "social_security_number",
        "address",
        "street_address",
        "home_address",
        "dob",
        "date_of_birth",
        "first_name",
        "last_name",
        "full_name",
        "username",
    }
)
_RAW_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b"),
    re.compile(r"\b(?:ghp|gho|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
)
_MASK_MARKER_RE = re.compile(r"(?:\*{3,}|…|\.{3}|<redacted>|\[REDACTED\])", re.IGNORECASE)


def _prefix(context: str) -> str:
    """Format an optional diagnostic context prefix for assertion messages."""
    return f"{context}: " if context else ""


def assert_status_code(
    got: int,
    expected: int | Collection[int],
    *,
    context: str = "",
) -> None:
    """Verify an HTTP or exit status code matches an expected code or set.

    Raises AssertionError with both actual and expected values on mismatch.
    """
    if isinstance(got, bool) or not isinstance(got, int):
        raise AssertionError(f"{_prefix(context)}status code must be int, got {got!r}")
    if isinstance(expected, bool):
        raise AssertionError(
            f"{_prefix(context)}expected status code must be int, got {expected!r}"
        )
    allowed = {expected} if isinstance(expected, int) else set(expected)
    if not allowed:
        raise AssertionError(f"{_prefix(context)}expected status code set must not be empty")
    if got not in allowed:
        raise AssertionError(
            f"{_prefix(context)}unexpected status code {got}; expected {sorted(allowed)}"
        )


def assert_exact_fields(
    payload: Mapping[str, Any],
    expected: Collection[str],
    *,
    context: str = "",
) -> None:
    """Verify a mapping exposes exactly the expected DTO response field names.

    Catches both missing contract fields and accidental extra field exposure.
    """
    if not isinstance(payload, Mapping):
        raise AssertionError(
            f"{_prefix(context)}expected mapping payload, got {type(payload).__name__}"
        )
    actual_keys = set(payload.keys())
    expected_keys = set(expected)
    missing = sorted(expected_keys - actual_keys)
    extra = sorted(actual_keys - expected_keys)
    if missing or extra:
        parts: list[str] = []
        if missing:
            parts.append(f"missing={missing}")
        if extra:
            parts.append(f"extra={extra}")
        raise AssertionError(f"{_prefix(context)}response shape mismatch ({', '.join(parts)})")


def assert_uuid_not_int(
    value: Any,
    *,
    field_name: str = "id",
    context: str = "",
) -> str:
    """Verify an entity identifier is a valid UUID string and not an int PK.

    Rejects integers, booleans, numeric strings, and non-UUID aliases, returning
    the canonical lowercase UUID string.
    """
    if isinstance(value, int):
        raise AssertionError(
            f"{_prefix(context)}{field_name} must be a UUID string, got integer {value!r}"
        )
    if not isinstance(value, str) or not value.strip():
        raise AssertionError(
            f"{_prefix(context)}{field_name} must be a non-empty UUID string, got {value!r}"
        )
    raw = value.strip()
    if raw.isdigit():
        raise AssertionError(
            f"{_prefix(context)}{field_name} must be a UUID string, got numeric value {raw!r}"
        )
    try:
        parsed = uuid.UUID(raw)
    except ValueError as exc:
        raise AssertionError(
            f"{_prefix(context)}{field_name} is not a valid UUID: {raw!r}"
        ) from exc
    return str(parsed)


def _scan_for_pii(
    data: Any,
    path: str,
    pii_keys: frozenset[str],
    allow_keys: frozenset[str],
    findings: list[str],
) -> int:
    """Recursively scan nested structures for PII keys and pattern matches.

    Records only field paths and finding categories, never raw PII values.
    """
    scanned = 0
    if isinstance(data, Mapping):
        for raw_key, val in data.items():
            key = str(raw_key)
            key_norm = key.lower().replace("-", "_")
            child_path = f"{path}.{key}" if path else key
            scanned += 1
            if key_norm in allow_keys:
                continue
            if key_norm in pii_keys and val not in (None, ""):
                findings.append(f"{child_path} (raw PII key {key_norm!r})")
            scanned += _scan_for_pii(val, child_path, pii_keys, allow_keys, findings)
    elif isinstance(data, list | tuple | set | frozenset):
        for idx, item in enumerate(data):
            scanned += _scan_for_pii(item, f"{path}[{idx}]", pii_keys, allow_keys, findings)
    elif isinstance(data, str):
        scanned += 1
        if _EMAIL_RE.search(data):
            findings.append(f"{path or '<root>'} (email pattern)")
        if _SSN_RE.search(data):
            findings.append(f"{path or '<root>'} (SSN pattern)")
        if _PHONE_RE.search(data):
            findings.append(f"{path or '<root>'} (phone pattern)")
    else:
        scanned += 1
    return scanned


def assert_no_pii_leak(
    data: Any,
    *,
    extra_keys: Collection[str] = (),
    allow_keys: Collection[str] = (),
    context: str = "",
) -> int:
    """Scan a payload or text for raw PII keys, emails, SSNs, or phone numbers.

    Raises AssertionError listing only redacted paths and categories on leaks,
    returning the total number of keys and values examined.
    """
    pii_keys = _PII_KEYS | {k.lower().replace("-", "_") for k in extra_keys}
    allowed = frozenset(k.lower().replace("-", "_") for k in allow_keys)
    findings: list[str] = []
    scanned = _scan_for_pii(data, "", pii_keys, allowed, findings)
    if findings:
        raise AssertionError(
            f"{_prefix(context)}PII leak detected in {len(findings)} location(s): "
            f"{', '.join(findings)}"
        )
    return scanned


def assert_masked_token(value: str, *, context: str = "") -> None:
    """Verify a logged or serialized token string is properly masked.

    Rejects known unmasked credential patterns and requires an explicit mask
    marker such as `****` or `[REDACTED]`.
    """
    if not isinstance(value, str) or not value.strip():
        raise AssertionError(f"{_prefix(context)}masked token value must be a non-empty string")
    for pattern in _RAW_SECRET_PATTERNS:
        if pattern.search(value):
            raise AssertionError(f"{_prefix(context)}unmasked secret or token pattern detected")
    if not _MASK_MARKER_RE.search(value):
        raise AssertionError(
            f"{_prefix(context)}token value is missing a mask marker (e.g. '****' or '[REDACTED]')"
        )


def assert_threshold(
    got: int | float,
    op: ThresholdOp,
    want: int | float,
    *,
    label: str = "value",
) -> None:
    """Verify a numeric metric satisfies a comparison against a threshold.

    Rejects booleans, NaN values, and unsupported operators explicitly.
    """
    if isinstance(got, bool) or not isinstance(got, int | float):
        raise AssertionError(f"{label}: expected numeric value, got {got!r}")
    if isinstance(want, bool) or not isinstance(want, int | float):
        raise AssertionError(f"{label}: expected numeric threshold, got {want!r}")
    if math.isnan(got) or math.isnan(want):
        raise AssertionError(f"{label}: NaN values are invalid ({got!r} {op} {want!r})")

    if op == "ge":
        ok = got >= want
    elif op == "gt":
        ok = got > want
    elif op == "eq":
        ok = got == want
    elif op == "lt":
        ok = got < want
    elif op == "le":
        ok = got <= want
    else:
        raise AssertionError(f"{label}: unsupported operator {op!r}")

    if not ok:
        raise AssertionError(f"{label}: expected {got} {op} {want}")


def assert_contains(
    haystack: str | Collection[Any],
    needle: Any,
    *,
    label: str = "value",
) -> None:
    """Verify `needle` is present in a string or collection.

    Raises AssertionError with a concise diagnostic snippet when absent.
    """
    if needle not in haystack:
        preview = haystack[:300] if isinstance(haystack, str) else repr(haystack)[:300]
        raise AssertionError(f"{label}: missing expected {needle!r} in {preview!r}")


def assert_not_contains(
    haystack: str | Collection[Any],
    needle: Any,
    *,
    label: str = "value",
) -> None:
    """Verify `needle` is absent from a string or collection.

    Raises AssertionError when the forbidden value appears.
    """
    if needle in haystack:
        raise AssertionError(f"{label}: found unexpected {needle!r}")


def assert_regex(
    text: str,
    pattern: str | re.Pattern[str],
    *,
    flags: int = 0,
    label: str = "value",
) -> re.Match[str]:
    """Verify `text` matches a regular expression and return the Match object.

    Supports either a raw pattern string or a pre-compiled `re.Pattern`.
    """
    compiled = re.compile(pattern, flags) if isinstance(pattern, str) else pattern
    match = compiled.search(text)
    if match is None:
        preview = text[:300]
        raise AssertionError(f"{label}: pattern {compiled.pattern!r} did not match {preview!r}")
    return match


def assert_all_checks(
    results: Sequence[CheckResult] | GateReport,
    *,
    gate: str = "checks",
) -> GateReport:
    """Verify a GateReport or sequence of CheckResult objects fully passes.

    Enforces non-empty results and `items_checked > 0` on every check before
    returning the validated GateReport.
    """
    report = (
        results if isinstance(results, GateReport) else GateReport(gate=gate, checks=list(results))
    )
    report.assert_passed()
    return report
