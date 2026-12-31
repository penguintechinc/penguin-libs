"""Structured gate results with mandatory denominator enforcement and reporting.

Any check recorded with `items_checked <= 0` automatically fails inside a
GateReport so a misconfigured or empty gate can never report a green pass.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any


class CheckStatus(IntEnum):
    """Integer status codes for individual gate checks.

    Uses IntEnum instead of strings to prevent drift across reports and
    serialized outputs.
    """

    PASS = 0
    FAIL = 1
    ERROR = 2
    SKIP = 3


@dataclass(frozen=True)
class CheckResult:
    """Outcome of a single named check including its examined-item count.

    Tracks `items_checked` explicitly alongside status, diagnostic message,
    structured details, and elapsed runtime in milliseconds.
    """

    name: str
    status: CheckStatus
    items_checked: int
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0

    @property
    def passed(self) -> bool:
        """Return True only when the check passed and examined at least one item.

        Enforces the zero-denominator invariant even when inspected standalone.
        """
        return self.status is CheckStatus.PASS and self.items_checked > 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this check result into a JSON-compatible dictionary.

        Includes both the integer status code and its readable label name.
        """
        return {
            "name": self.name,
            "status": int(self.status),
            "status_name": self.status.name,
            "items_checked": self.items_checked,
            "message": self.message,
            "details": dict(self.details),
            "duration_ms": round(self.duration_ms, 3),
        }


def _xml_escape(text: str) -> str:
    """Escape XML special characters for safe JUnit XML text serialization."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _xml_attr(text: str) -> str:
    """Format and escape a double-quoted XML attribute value."""
    escaped = _xml_escape(text).replace('"', "&quot;").replace("'", "&apos;")
    return f'"{escaped}"'


def _enforce_denominator(result: CheckResult) -> CheckResult:
    """Force checks with `items_checked <= 0` to fail loudly.

    Converts PASS and SKIP results with zero or negative denominators to FAIL
    while preserving ERROR status with an appended diagnostic note.
    """
    if result.items_checked > 0:
        return result
    note = f"[zero-denominator] items_checked={result.items_checked} must be > 0"
    if result.status is CheckStatus.ERROR:
        if note in result.message:
            return result
        msg = f"{result.message}; {note}" if result.message else note
        return CheckResult(
            name=result.name,
            status=CheckStatus.ERROR,
            items_checked=result.items_checked,
            message=msg,
            details=dict(result.details),
            duration_ms=result.duration_ms,
        )
    if result.status is CheckStatus.FAIL and note in result.message:
        return result
    orig = result.status.name
    msg = (
        f"{result.message}; {note} (original status: {orig})"
        if result.message
        else f"{note} (original status: {orig})"
    )
    details = dict(result.details)
    details["original_status"] = orig
    return CheckResult(
        name=result.name,
        status=CheckStatus.FAIL,
        items_checked=result.items_checked,
        message=msg,
        details=details,
        duration_ms=result.duration_ms,
    )


@dataclass
class GateReport:
    """Aggregated collection of CheckResult items representing one gate run.

    Automatically fails checks with `items_checked <= 0` and treats an empty
    report as failed so silent no-ops never pass verification.
    """

    gate: str
    checks: list[CheckResult] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Normalize all initial checks against the non-zero denominator rule."""
        self.checks = [_enforce_denominator(item) for item in self.checks]

    def add(self, result: CheckResult) -> CheckResult:
        """Append a single check result after enforcing denominator rules.

        Returns the normalized CheckResult that was stored in the report.
        """
        normalized = _enforce_denominator(result)
        self.checks.append(normalized)
        return normalized

    def extend(self, results: Iterable[CheckResult]) -> None:
        """Append multiple check results with denominator enforcement on each.

        Preserves input order while rejecting zero-denominator passes.
        """
        for item in results:
            self.add(item)

    @property
    def total_items_checked(self) -> int:
        """Return total positive items examined across all checks in this gate.

        Clamps negative entries to zero so they cannot cancel valid counts.
        """
        return sum(max(0, c.items_checked) for c in self.checks)

    @property
    def passed_checks(self) -> list[CheckResult]:
        """Return all checks that passed with a strictly positive denominator."""
        return [c for c in self.checks if c.passed]

    @property
    def failed_checks(self) -> list[CheckResult]:
        """Return all checks that did not pass or lacked examined items."""
        return [c for c in self.checks if not c.passed]

    @property
    def total_duration_ms(self) -> float:
        """Return the summed runtime in milliseconds across recorded checks."""
        return sum(c.duration_ms for c in self.checks)

    @property
    def passed(self) -> bool:
        """Return True only when checks exist, none failed, and items > 0.

        Empty reports fail closed to uphold verification integrity.
        """
        return bool(self.checks) and not self.failed_checks and self.total_items_checked > 0

    def exit_code(self) -> int:
        """Return process exit code 0 when passed, else 1."""
        return 0 if self.passed else 1

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full gate report into a JSON-compatible dictionary."""
        return {
            "gate": self.gate,
            "passed": self.passed,
            "checks_total": len(self.checks),
            "checks_passed": len(self.passed_checks),
            "checks_failed": len(self.failed_checks),
            "total_items_checked": self.total_items_checked,
            "total_duration_ms": round(self.total_duration_ms, 3),
            "metadata": dict(self.metadata),
            "checks": [c.to_dict() for c in self.checks],
        }

    def to_json(self, indent: int = 2) -> str:
        """Render the gate report as formatted UTF-8 JSON text."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_junit_xml(self) -> str:
        """Render the gate report as a JUnit XML testsuite document.

        Escapes all attribute values and element text without external XML libs.
        """
        tests = len(self.checks)
        failures = sum(1 for c in self.checks if c.status in (CheckStatus.FAIL, CheckStatus.SKIP))
        errors = sum(1 for c in self.checks if c.status is CheckStatus.ERROR)
        duration_s = self.total_duration_ms / 1000.0
        lines = [
            '<?xml version="1.0" encoding="utf-8"?>',
            (
                f"<testsuite name={_xml_attr(self.gate)} tests={_xml_attr(str(tests))} "
                f"failures={_xml_attr(str(failures))} errors={_xml_attr(str(errors))} "
                f"time={_xml_attr(f'{duration_s:.3f}')}>"
            ),
        ]
        if not self.checks:
            lines.append(
                f'  <testcase classname={_xml_attr(self.gate)} name="non-empty-gate" time="0.000">'
            )
            lines.append('    <failure message="Gate recorded zero checks"/>')
            lines.append("  </testcase>")
        for check in self.checks:
            case_s = check.duration_ms / 1000.0
            lines.append(
                f"  <testcase classname={_xml_attr(self.gate)} "
                f"name={_xml_attr(check.name)} "
                f"time={_xml_attr(f'{case_s:.3f}')}>"
            )
            if check.status is CheckStatus.ERROR:
                lines.append(
                    f"    <error message={_xml_attr(check.message or check.status.name)}>"
                    f"{_xml_escape(check.message)}</error>"
                )
            elif not check.passed:
                lines.append(
                    f"    <failure message={_xml_attr(check.message or check.status.name)}>"
                    f"{_xml_escape(check.message)}</failure>"
                )
            lines.append("  </testcase>")
        lines.append("</testsuite>")
        return "\n".join(lines) + "\n"

    def to_table(self) -> str:
        """Render the gate report as a compact Markdown table with totals.

        Always prints check counts and total examined items for clear audits.
        """
        lines = [
            "| check | status | items | duration_ms | message |",
            "| --- | --- | ---: | ---: | --- |",
        ]
        for check in self.checks:
            msg = check.message.replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {check.name} | {check.status.name} | {check.items_checked} | "
                f"{check.duration_ms:.1f} | {msg} |"
            )
        status_label = "PASS" if self.passed else "FAIL"
        lines.append("")
        lines.append(
            f"gate={self.gate} result={status_label} "
            f"checks={len(self.checks)} passed={len(self.passed_checks)} "
            f"failed={len(self.failed_checks)} items_checked={self.total_items_checked}"
        )
        return "\n".join(lines)

    def assert_passed(self) -> None:
        """Raise AssertionError with the rendered table when the gate did not pass.

        Explicitly rejects empty reports and zero-denominator checks.
        """
        if not self.passed:
            raise AssertionError(f"Gate {self.gate!r} failed:\n{self.to_table()}")
