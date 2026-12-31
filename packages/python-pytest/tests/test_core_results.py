"""Unit tests for CheckStatus, CheckResult, and GateReport reporting."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import pytest

from penguin_pytest.core.results import CheckResult, CheckStatus, GateReport


def test_check_result_passed_and_serialization() -> None:
    """Verify CheckResult requires PASS status and strictly positive items."""
    ok = CheckResult(
        name="lint",
        status=CheckStatus.PASS,
        items_checked=5,
        message="clean",
        details={"tool": "ruff"},
        duration_ms=12.3456,
    )
    assert ok.passed is True
    data = ok.to_dict()
    assert data["status"] == 0
    assert data["status_name"] == "PASS"
    assert data["items_checked"] == 5
    assert data["duration_ms"] == 12.346

    zero = CheckResult(name="empty", status=CheckStatus.PASS, items_checked=0)
    assert zero.passed is False


def test_gate_report_enforces_zero_denominator_on_init_and_add() -> None:
    """Verify zero or negative items_checked fail automatically in GateReport."""
    report = GateReport(
        gate="audit",
        checks=[
            CheckResult(name="zero-pass", status=CheckStatus.PASS, items_checked=0),
            CheckResult(name="zero-skip", status=CheckStatus.SKIP, items_checked=0, message="na"),
            CheckResult(name="neg-error", status=CheckStatus.ERROR, items_checked=-2),
            CheckResult(name="valid", status=CheckStatus.PASS, items_checked=3, duration_ms=4.0),
        ],
    )
    assert report.passed is False
    assert report.exit_code() == 1
    assert report.total_items_checked == 3
    assert len(report.passed_checks) == 1
    assert len(report.failed_checks) == 3

    by_name = {c.name: c for c in report.checks}
    assert by_name["zero-pass"].status is CheckStatus.FAIL
    assert by_name["zero-pass"].details["original_status"] == "PASS"
    assert by_name["zero-skip"].status is CheckStatus.FAIL
    assert by_name["zero-skip"].details["original_status"] == "SKIP"
    assert by_name["neg-error"].status is CheckStatus.ERROR
    assert "zero-denominator" in by_name["neg-error"].message

    added = report.add(
        CheckResult(name="zero-err-msg", status=CheckStatus.ERROR, items_checked=0, message="boom")
    )
    assert "boom; [zero-denominator]" in added.message

    # Re-adding already-normalized FAIL/ERROR checks must stay idempotent.
    second = GateReport(gate="agg")
    readded_fail = second.add(by_name["zero-pass"])
    readded_err = second.add(added)
    assert readded_fail.message.count("[zero-denominator]") == 1
    assert readded_err.message.count("[zero-denominator]") == 1

    with pytest.raises(AssertionError, match="Gate 'audit' failed"):
        report.assert_passed()


def test_gate_report_empty_fails_closed_and_formats_junit() -> None:
    """Verify empty GateReport fails closed and emits valid JUnit XML."""
    empty = GateReport(gate="empty-gate")
    assert empty.passed is False
    assert empty.exit_code() == 1
    xml_text = empty.to_junit_xml()
    root = ET.fromstring(xml_text)
    assert root.attrib["name"] == "empty-gate"
    assert root.attrib["tests"] == "0"
    assert root.find(".//failure") is not None


def test_gate_report_passing_and_all_renderers() -> None:
    """Verify passing GateReport JSON, JUnit XML, and Markdown table rendering."""
    report = GateReport(gate="smoke", metadata={"env": "local"})
    report.extend(
        [
            CheckResult(name="health", status=CheckStatus.PASS, items_checked=2, duration_ms=1.5),
            CheckResult(name="ready", status=CheckStatus.PASS, items_checked=1, duration_ms=2.5),
        ]
    )
    assert report.passed is True
    assert report.exit_code() == 0
    assert report.total_items_checked == 3
    assert report.total_duration_ms == pytest.approx(4.0)
    report.assert_passed()

    parsed = json.loads(report.to_json())
    assert parsed["passed"] is True
    assert parsed["checks_passed"] == 2
    assert parsed["metadata"] == {"env": "local"}

    junit = ET.fromstring(report.to_junit_xml())
    assert junit.attrib["failures"] == "0"
    assert junit.attrib["errors"] == "0"
    assert len(junit.findall("testcase")) == 2

    table = report.to_table()
    assert "gate=smoke result=PASS checks=2 passed=2 failed=0 items_checked=3" in table


def test_gate_report_junit_includes_errors_and_failures() -> None:
    """Verify JUnit XML emits error and failure tags matching check statuses."""
    report = GateReport(
        gate="mixed",
        checks=[
            CheckResult(name="ok", status=CheckStatus.PASS, items_checked=1),
            CheckResult(name="bad", status=CheckStatus.FAIL, items_checked=2, message="a|b\nc"),
            CheckResult(name="err", status=CheckStatus.ERROR, items_checked=1, message="oops"),
        ],
    )
    root = ET.fromstring(report.to_junit_xml())
    assert root.attrib["failures"] == "1"
    assert root.attrib["errors"] == "1"
    assert root.find(".//failure") is not None
    assert root.find(".//error") is not None
    assert "a\\|b c" in report.to_table()
