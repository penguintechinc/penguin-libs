"""Offline tests for `penguin_pytest.web_cli.native_bridge`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from penguin_pytest.web_cli import (
    CoverageSummary,
    NativeSuiteRunner,
    check_coverage_file,
    parse_cobertura_xml,
    parse_go_coverprofile,
    parse_jest_coverage_summary,
    parse_lcov,
    parse_native_test_counts,
)


def test_coverage_summary_zero_branches_is_none() -> None:
    """Zero-total dimensions return None and never masquerade as 100%."""
    summary = CoverageSummary(lines_hit=8999, lines_total=10000, format="test", files_count=1)
    assert summary.branches_pct is None
    assert summary.functions_pct is None
    assert summary.statements_pct is None
    assert summary.lines_pct is not None
    assert summary.lines_pct < 90.0
    serialized = summary.to_dict()
    assert serialized["branches_pct"] is None
    assert serialized["lines_total"] == 10000


def test_parse_lcov_variants() -> None:
    """parse_lcov handles summary counters, DA/BRDA/FNDA fallbacks, and rejects bad inputs."""
    lcov_text = """
SF:src/a.rs
LF:10
LH:9
BRF:4
BRH:4
FNF:2
FNH:2
end_of_record
SF:src/b.dart
DA:1,3
DA:2,0
BRDA:1,0,0,1
BRDA:1,0,1,-
FNDA:1,main
FNDA:0,unused
"""
    summary = parse_lcov(lcov_text)
    assert summary.files_count == 2
    assert (summary.lines_hit, summary.lines_total) == (10, 12)
    assert (summary.branches_hit, summary.branches_total) == (5, 6)
    assert (summary.functions_hit, summary.functions_total) == (3, 4)

    with pytest.raises(ValueError, match="Empty or invalid"):
        parse_lcov("   \n")
    with pytest.raises(ValueError, match="DA line"):
        parse_lcov("SF:a.rs\nDA:10\nend_of_record\n")
    with pytest.raises(ValueError, match="BRDA line"):
        parse_lcov("SF:a.rs\nBRDA:1,0\nend_of_record\n")
    with pytest.raises(ValueError, match="FNDA line"):
        parse_lcov("SF:a.rs\nFNDA:1\nend_of_record\n")


def test_parse_cobertura_xml_variants() -> None:
    """parse_cobertura_xml aggregates multi-package lines/branches and blocks ENTITY."""
    xml_text = """<?xml version="1.0"?>
<coverage lines-valid="4" lines-covered="4" branches-valid="4" branches-covered="4">
  <packages>
    <package name="a">
      <classes>
        <class filename="a.py">
          <lines>
            <line number="1" hits="2" />
            <line number="2" hits="1" branch="true" condition-coverage="50% (1/2)" />
          </lines>
        </class>
        <class filename="b.py">
          <lines>
            <line number="1" hits="1" branch="true" condition-coverage="100% (2/2)" />
            <line number="2" hits="0" />
          </lines>
        </class>
      </classes>
    </package>
  </packages>
</coverage>
"""
    summary = parse_cobertura_xml(xml_text)
    assert summary.files_count == 2
    assert (summary.lines_hit, summary.lines_total) == (3, 4)
    assert (summary.branches_hit, summary.branches_total) == (3, 4)

    header_only = parse_cobertura_xml(
        '<coverage lines-valid="10" lines-covered="9" branches-valid="4" branches-covered="4"/>'
    )
    assert (header_only.lines_hit, header_only.lines_total) == (9, 10)
    assert (header_only.branches_hit, header_only.branches_total) == (4, 4)

    with pytest.raises(ValueError, match="Empty"):
        parse_cobertura_xml("")
    with pytest.raises(ValueError, match="ENTITY"):
        parse_cobertura_xml('<!DOCTYPE x [<!ENTITY lol "a">]><coverage/>')
    with pytest.raises(ValueError, match="missing <coverage>"):
        parse_cobertura_xml("<html></html>")
    with pytest.raises(ValueError, match="no line coverage"):
        parse_cobertura_xml("<coverage></coverage>")
    with pytest.raises(ValueError, match="missing hits"):
        parse_cobertura_xml('<coverage><line number="1"/></coverage>')
    with pytest.raises(ValueError, match="condition-coverage"):
        parse_cobertura_xml('<coverage><line number="1" hits="1" branch="true"/></coverage>')


def test_parse_go_coverprofile_variants() -> None:
    """parse_go_coverprofile computes line and statement counts with branches_pct=None."""
    profile = """mode: atomic
pkg/a.go:10.2,12.5 3 1
pkg/a.go:12.5,14.2 1 0
"""
    summary = parse_go_coverprofile(profile)
    assert summary.files_count == 1
    assert (summary.statements_hit, summary.statements_total) == (3, 4)
    assert (summary.lines_hit, summary.lines_total) == (3, 5)
    assert summary.branches_total == 0
    assert summary.branches_pct is None

    for bad in (
        "",
        "mode: bogus\n",
        "mode: set\n",
        "mode: set\nnot-a-valid-line\n",
        "mode: set\npkg/a.go:10.1,5.1 1 1\n",
    ):
        with pytest.raises(ValueError):
            parse_go_coverprofile(bad)


def test_parse_jest_coverage_summary_ignores_fake_pct() -> None:
    """parse_jest_coverage_summary ignores Jest's pct=100 lie on 0/0 branches."""
    raw = json.dumps(
        {
            "total": {
                "lines": {"covered": 9, "total": 10, "pct": 90},
                "branches": {"covered": 0, "total": 0, "pct": 100},
                "functions": {"covered": 2, "total": 2, "pct": 100},
                "statements": {"covered": 10, "total": 10, "pct": 100},
            },
            "src/app.ts": {},
        }
    )
    summary = parse_jest_coverage_summary(raw)
    assert summary.files_count == 1
    assert summary.branches_pct is None
    assert summary.lines_pct == 90.0

    for bad in (
        "{not json",
        "{}",
        '{"total": []}',
        '{"total": {"lines": "bad"}}',
        '{"total": {"lines": {"covered": true, "total": 1}}}',
        '{"total": {"lines": {"covered": 2, "total": 1}}}',
    ):
        with pytest.raises(ValueError):
            parse_jest_coverage_summary(bad)


def test_check_coverage_file_enforces_branches_and_errors(tmp_path: Path) -> None:
    """check_coverage_file fails on 0/0 branches when required and passes when opted out."""
    go_cov = tmp_path / "cover.out"
    go_cov.write_text("mode: count\npkg/a.go:1.1,10.1 10 1\n", encoding="utf-8")

    fail_branches = check_coverage_file("go", go_cov, min_pct=90.0, require_branches=True)
    assert not fail_branches.passed
    assert any("0/0 (n/a)" in c.message for c in fail_branches.failed_checks)

    ok_no_branches = check_coverage_file("go", go_cov, min_pct=90.0, require_branches=False)
    assert ok_no_branches.passed
    assert any("0/0 (n/a)" in c.message for c in ok_no_branches.passed_checks)

    jest_cov = tmp_path / "coverage-summary.json"
    jest_cov.write_text(
        json.dumps(
            {
                "total": {
                    "lines": {"covered": 10, "total": 10},
                    "branches": {"covered": 9, "total": 10},
                    "functions": {"covered": 5, "total": 5},
                    "statements": {"covered": 8, "total": 10},
                }
            }
        ),
        encoding="utf-8",
    )
    jest_fail = check_coverage_file("jest", jest_cov, min_pct=90.0)
    assert not jest_fail.passed
    assert {c.name for c in jest_fail.failed_checks} == {"coverage-statements"}

    assert not check_coverage_file("lcov", tmp_path / "missing.info").passed
    bad_file = tmp_path / "bad.info"
    bad_file.write_text("garbage\n", encoding="utf-8")
    assert not check_coverage_file("lcov", bad_file).passed

    with pytest.raises(ValueError, match="Unsupported coverage format"):
        check_coverage_file("unknown", go_cov)
    with pytest.raises(ValueError, match="min_pct"):
        check_coverage_file("go", go_cov, min_pct=0)


def test_parse_native_test_counts_all_languages() -> None:
    """parse_native_test_counts handles Rust, Go, Jest, Vitest, Node, Flutter, and custom."""
    assert parse_native_test_counts("rust", "test result: ok. 12 passed; 0 failed; 0 ignored") == (
        12,
        0,
    )
    assert parse_native_test_counts("rust", "Summary [0.5s] 5 tests run: 4 passed, 1 failed") == (
        4,
        1,
    )
    assert parse_native_test_counts("rust", "no output") == (0, 0)
    assert parse_native_test_counts("go", "--- PASS: TestA (0.0s)\n--- FAIL: TestB (0.0s)\n") == (
        1,
        1,
    )
    assert parse_native_test_counts(
        "go", "ok  example.com/pkg 0.1s\nFAIL example.com/b 0.1s\n"
    ) == (1, 1)
    assert parse_native_test_counts("jest", "Tests: 1 failed, 2 skipped, 14 passed, 17 total") == (
        14,
        1,
    )
    assert parse_native_test_counts("vitest", "Tests  2 failed | 8 passed (10)") == (8, 2)
    assert parse_native_test_counts("node", "\u2139 tests 6\n\u2139 pass 6\n\u2139 fail 0\n") == (
        6,
        0,
    )
    assert parse_native_test_counts("js", "nothing here") == (0, 0)
    assert parse_native_test_counts("flutter", "00:01 +7 -1: Some tests failed.") == (7, 1)
    assert parse_native_test_counts("flutter", "00:01 +9: All tests passed!") == (9, 0)
    assert parse_native_test_counts("flutter", "compiling...") == (0, 0)
    assert parse_native_test_counts(
        "generic", "RAN=3 ERR=1", count_pattern=r"RAN=(\d+) ERR=(\d+)"
    ) == (3, 1)
    assert parse_native_test_counts("generic", "nope", count_pattern=r"RAN=(\d+)") == (0, 0)
    assert parse_native_test_counts("generic", "anything") == (0, 0)


def test_native_suite_runner_presets_and_failures(tmp_path: Path) -> None:
    """NativeSuiteRunner enforces exit codes, test counts, and merged coverage gates."""
    lcov = tmp_path / "lcov.info"
    lcov.write_text("SF:src/lib.rs\nLF:10\nLH:10\nBRF:2\nBRH:2\nend_of_record\n", encoding="utf-8")
    go_cov = tmp_path / "cover.out"
    go_cov.write_text("mode: set\npkg/a.go:1.1,10.1 10 1\n", encoding="utf-8")
    jest_cov = tmp_path / "summary.json"
    jest_cov.write_text(
        json.dumps(
            {
                "total": {
                    "lines": {"covered": 10, "total": 10},
                    "branches": {"covered": 10, "total": 10},
                    "functions": {"covered": 10, "total": 10},
                    "statements": {"covered": 10, "total": 10},
                }
            }
        ),
        encoding="utf-8",
    )

    runner = NativeSuiteRunner()
    assert runner.run_rust(
        (sys.executable, "-c", "print('test result: ok. 3 passed; 0 failed')"),
        coverage_path=lcov,
    ).passed
    assert runner.run_go(
        (sys.executable, "-c", "print('--- PASS: TestOne (0.0s)')"),
        coverage_path=go_cov,
    ).passed
    assert runner.run_jest(
        (sys.executable, "-c", "print('Tests: 4 passed, 4 total')"),
        coverage_path=jest_cov,
    ).passed
    assert runner.run_flutter(
        (sys.executable, "-c", "print('00:01 +5: All tests passed!')"),
        coverage_path=lcov,
    ).passed

    zero_tests = runner.run_suite(
        "empty-rust",
        (sys.executable, "-c", "print('nothing ran')"),
        language="rust",
    )
    assert not zero_tests.passed

    nonzero = runner.run_suite(
        "fail-rust",
        (
            sys.executable,
            "-c",
            "import sys; print('test result: FAILED. 1 passed; 1 failed'); sys.exit(1)",
        ),
        language="rust",
    )
    assert not nonzero.passed

    timeout = runner.run_suite(
        "hang",
        (sys.executable, "-c", "import time; time.sleep(10)"),
        language="rust",
        timeout=0.5,
    )
    assert not timeout.passed

    missing = runner.run_suite("missing", ("nonexistent-native-bin-xyz",))
    assert not missing.passed

    with pytest.raises(ValueError, match="supplied together"):
        runner.run_suite("bad-args", (sys.executable, "-c", "pass"), coverage_format="lcov")
