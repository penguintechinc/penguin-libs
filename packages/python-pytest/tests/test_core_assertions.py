"""Unit tests for fail-loud assertion helpers in core.assertions."""

from __future__ import annotations

import re
import uuid

import pytest

from penguin_pytest.core.assertions import (
    assert_all_checks,
    assert_contains,
    assert_exact_fields,
    assert_masked_token,
    assert_no_pii_leak,
    assert_not_contains,
    assert_regex,
    assert_status_code,
    assert_threshold,
    assert_uuid_not_int,
)
from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport


def _fake_github_token() -> str:
    """Assemble a synthetic GitHub-shaped token at runtime for tests."""
    return "gh" + "p_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF"


def test_assert_status_code() -> None:
    """Verify status code matching handles single ints, sets, and invalid inputs."""
    assert_status_code(200, 200)
    assert_status_code(201, {200, 201}, context="create")
    with pytest.raises(AssertionError, match="unexpected status code 404"):
        assert_status_code(404, 200, context="get")
    with pytest.raises(AssertionError, match="must be int"):
        assert_status_code(True, 1)
    with pytest.raises(AssertionError, match="expected status code must be int"):
        assert_status_code(200, True)
    with pytest.raises(AssertionError, match="must not be empty"):
        assert_status_code(200, [])


def test_assert_exact_fields() -> None:
    """Verify DTO response shape checks catch both missing and extra keys."""
    assert_exact_fields({"id": "abc", "status": 1}, {"id", "status"})
    with pytest.raises(AssertionError, match="missing=\\['status'\\]"):
        assert_exact_fields({"id": "abc"}, {"id", "status"}, context="user")
    with pytest.raises(AssertionError, match="extra=\\['secret'\\]"):
        assert_exact_fields({"id": "abc", "secret": "x"}, {"id"})
    with pytest.raises(AssertionError, match="expected mapping"):
        assert_exact_fields(["not", "a", "mapping"], {"id"})  # type: ignore[arg-type]


def test_assert_uuid_not_int() -> None:
    """Verify UUID checks accept valid UUIDs and reject ints and display aliases."""
    raw = str(uuid.uuid4()).upper()
    assert assert_uuid_not_int(raw) == raw.lower()
    for bad in (42, True, "", "  ", "12345", "alice-smith"):
        with pytest.raises(AssertionError):
            assert_uuid_not_int(bad, context="row")


def test_assert_no_pii_leak_and_redaction() -> None:
    """Verify PII detection catches raw keys and regex patterns without echoing values."""
    clean = {
        "public_id": str(uuid.uuid4()),
        "tags": ["alpha", 123, {"custom": "safe"}],
        "email": "",
    }
    assert assert_no_pii_leak(clean) > 0
    assert assert_no_pii_leak({"username": "allowed-alias"}, allow_keys={"username"}) > 0

    raw_email = "person" + "@" + "example.org"
    with pytest.raises(AssertionError) as exc_info:
        assert_no_pii_leak({"profile": {"contact": raw_email}})
    assert "email pattern" in str(exc_info.value)
    assert raw_email not in str(exc_info.value)

    with pytest.raises(AssertionError, match="raw PII key 'phone'"):
        assert_no_pii_leak({"phone": "not-a-pattern"}, context="resp")
    with pytest.raises(AssertionError, match="SSN pattern"):
        assert_no_pii_leak("123-45-6789")
    with pytest.raises(AssertionError, match="phone pattern"):
        assert_no_pii_leak("Call (555) 234-5678")
    with pytest.raises(AssertionError, match="raw PII key 'badge_id'"):
        assert_no_pii_leak({"badge_id": "X-99"}, extra_keys={"badge_id"})


def test_assert_masked_token() -> None:
    """Verify masked token helper rejects raw secrets and missing mask markers."""
    assert_masked_token("tok_****1234")
    assert_masked_token("[REDACTED]")
    with pytest.raises(AssertionError, match="non-empty"):
        assert_masked_token("")
    with pytest.raises(AssertionError, match="unmasked secret"):
        assert_masked_token(f"{_fake_github_token()}****")
    with pytest.raises(AssertionError, match="missing a mask marker"):
        assert_masked_token("plain_value_1234")


def test_assert_threshold() -> None:
    """Verify numeric threshold operators and rejection of invalid inputs."""
    assert_threshold(5, "ge", 5)
    assert_threshold(6, "gt", 5)
    assert_threshold(5.0, "eq", 5)
    assert_threshold(4, "lt", 5)
    assert_threshold(5, "le", 5)
    with pytest.raises(AssertionError, match="expected 4 ge 5"):
        assert_threshold(4, "ge", 5, label="cov")
    with pytest.raises(AssertionError, match="numeric value"):
        assert_threshold(True, "eq", 1)
    with pytest.raises(AssertionError, match="numeric threshold"):
        assert_threshold(1, "eq", False)
    with pytest.raises(AssertionError, match="NaN"):
        assert_threshold(float("nan"), "ge", 1)
    with pytest.raises(AssertionError, match="unsupported operator"):
        assert_threshold(1, "ne", 2)  # type: ignore[arg-type]


def test_assert_contains_not_contains_regex_and_all_checks() -> None:
    """Verify containment, regex, and aggregated GateReport assertion helpers."""
    assert_contains("hello world", "world")
    assert_contains(["a", "b"], "a")
    with pytest.raises(AssertionError, match="missing expected"):
        assert_contains("hello", "zzz", label="out")

    assert_not_contains("hello", "zzz")
    with pytest.raises(AssertionError, match="unexpected"):
        assert_not_contains("hello", "ell", label="out")

    match = assert_regex("ver=1.2.3", re.compile(r"ver=(\d+\.\d+\.\d+)"))
    assert match.group(1) == "1.2.3"
    with pytest.raises(AssertionError, match="did not match"):
        assert_regex("abc", r"\d+", label="ver")

    report = assert_all_checks(
        [CheckResult(name="c1", status=CheckStatus.PASS, items_checked=2)],
        gate="unit",
    )
    assert isinstance(report, GateReport)
    assert assert_all_checks(report).passed is True
    with pytest.raises(AssertionError, match="zero-denominator"):
        assert_all_checks([CheckResult(name="c0", status=CheckStatus.PASS, items_checked=0)])
