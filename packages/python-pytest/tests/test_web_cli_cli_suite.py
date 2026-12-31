"""Offline tests for `penguin_pytest.web_cli.cli_suite`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from penguin_pytest.core.results import CheckStatus
from penguin_pytest.web_cli import (
    CliSuite,
    CliTestCase,
    check_cli_token_hygiene,
    check_metrics_parity,
    compare_golden_snapshot,
    validate_config_corpus,
)


def _write_fake_cli(tmp_path: Path, code: str, name: str = "fake_cli.py") -> Path:
    """Create a temporary Python script invoked as a black-box CLI."""
    script = tmp_path / name
    script.write_text(code, encoding="utf-8")
    return script


def test_cli_suite_validation_errors() -> None:
    """CliSuite and CliTestCase reject empty names, binaries, or exit-code sets."""
    with pytest.raises(ValueError, match="binary must not be empty"):
        CliSuite("   ")
    with pytest.raises(ValueError, match="non-empty"):
        CliSuite([])
    with pytest.raises(ValueError, match="name must not be empty"):
        CliTestCase(name=" ", args=("--help",))
    with pytest.raises(ValueError, match="expected_exit_code"):
        CliTestCase(name="bad", args=("--help",), expected_exit_code=())


def test_cli_suite_standard_smoke_and_assertions(tmp_path: Path) -> None:
    """CliSuite executes --help, --version, output checks, snapshots, and env merges."""
    script = _write_fake_cli(
        tmp_path,
        """
import os, sys, time
args = sys.argv[1:]
if args == ["--help"]:
    print("Usage: demo [OPTIONS]\\nOptions:\\n  --help  Show help")
elif args == ["--version"]:
    print("demo 1.2.3")
elif args == ["echo-env"]:
    print(f"OUT:{os.environ.get('PTF_A', '')}:{os.environ.get('PTF_B', '')}")
    sys.stderr.write("WARN:sample\\n")
elif args == ["stdin"]:
    data = sys.stdin.read()
    print(f"GOT:{data.strip()}")
elif args == ["sleep"]:
    time.sleep(10.0)
else:
    sys.stderr.write("unknown command\\n")
    sys.exit(2)
""",
    )
    suite = CliSuite((sys.executable, str(script)), default_env={"PTF_A": "one"})
    smoke = suite.run_standard_smoke()
    assert smoke.passed
    assert smoke.total_items_checked >= 4

    snap_path = tmp_path / "snaps" / "echo.snap"
    echo_case = CliTestCase(
        name="echo-env",
        args=("echo-env",),
        stdout_contains=("OUT:one:two",),
        stdout_not_contains=("SECRET",),
        stdout_regex=r"OUT:\w+:\w+",
        stderr_contains=("WARN:",),
        stderr_not_contains=("FATAL:",),
        stderr_regex=r"WARN:sample",
        env={"PTF_B": "two"},
        snapshot_path=snap_path,
    )
    updated = suite.run_case(echo_case, update_snapshots=True)
    assert updated.passed
    assert snap_path.is_file()

    matched = suite.run_case(echo_case)
    assert matched.passed

    stdin_case = CliTestCase(
        name="stdin", args=("stdin",), stdin="hello\n", stdout_contains=("GOT:hello",)
    )
    assert suite.run_case(stdin_case).passed

    bad_case = CliTestCase(
        name="mismatch",
        args=("echo-env",),
        expected_exit_code=0,
        stdout_contains=("MISSING_OUT",),
        stdout_not_contains=("OUT:",),
        stdout_regex=r"^NOPE$",
        stderr_contains=("MISSING_ERR",),
        stderr_not_contains=("WARN:",),
        stderr_regex=r"^NOERR$",
        env={"PTF_B": "different"},
        snapshot_path=snap_path,
    )
    failed = suite.run_case(bad_case)
    assert not failed.passed
    assert failed.status is CheckStatus.FAIL
    assert "Snapshot mismatch" in failed.message

    timeout_res = suite.run_case(CliTestCase(name="hang", args=("sleep",), timeout=0.5))
    assert not timeout_res.passed
    assert "timed out" in timeout_res.message

    arg_leak = suite.run_case(CliTestCase(name="leak", args=("--token", "supersecret123")))
    assert not arg_leak.passed
    assert "supersecret123" not in arg_leak.message

    empty_report = suite.run_all([])
    assert not empty_report.passed
    assert empty_report.total_items_checked == 0


def test_cli_suite_missing_binary() -> None:
    """CliSuite reports ERROR instead of raising when executable does not exist."""
    suite = CliSuite("definitely-nonexistent-ptf-binary-xyz")
    res = suite.run_case(CliTestCase(name="missing", args=("--help",)))
    assert res.status is CheckStatus.ERROR
    assert not res.passed


def test_compare_golden_snapshot_states(tmp_path: Path) -> None:
    """compare_golden_snapshot handles missing, update, normalize, match, and diff."""
    snap = tmp_path / "tree.snap"
    missing = compare_golden_snapshot("alpha\nbeta\n", snap)
    assert not missing.passed
    assert "missing" in missing.message.lower()

    updated = compare_golden_snapshot(
        "alpha\n2026-01-01\n",
        snap,
        update=True,
        normalize=lambda s: s.replace("2026-01-01", "<DATE>"),
    )
    assert updated.passed
    assert snap.read_text(encoding="utf-8") == "alpha\n<DATE>\n"

    ok = compare_golden_snapshot(
        "alpha\n2026-05-05\n", snap, normalize=lambda s: s.replace("2026-05-05", "<DATE>")
    )
    assert ok.passed

    diff = compare_golden_snapshot("alpha\ngamma\n", snap)
    assert not diff.passed
    assert "-<DATE>" in diff.details["diff"]
    assert "+gamma" in diff.details["diff"]


def test_validate_config_corpus_all_outcomes(tmp_path: Path) -> None:
    """validate_config_corpus enforces valid=0, invalid!=0, diagnostic, and non-empty dirs."""
    validator = _write_fake_cli(
        tmp_path,
        """
import json, sys, time
from pathlib import Path
data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
mode = data.get("mode")
if mode == "ok":
    sys.exit(0)
if mode == "bad":
    sys.stderr.write("invalid field\\n")
    sys.exit(1)
if mode == "silent-bad":
    sys.exit(1)
if mode == "hang":
    time.sleep(10.0)
sys.exit(0)
""",
        name="validate.py",
    )
    valid_dir = tmp_path / "valid"
    invalid_dir = tmp_path / "invalid"
    valid_dir.mkdir()
    invalid_dir.mkdir()
    (valid_dir / "good.json").write_text('{"mode": "ok"}', encoding="utf-8")
    (invalid_dir / "bad.json").write_text('{"mode": "bad"}', encoding="utf-8")

    ok_report = validate_config_corpus(
        lambda p: (sys.executable, str(validator), str(p)),
        valid_dir,
        invalid_dir,
    )
    assert ok_report.passed
    assert ok_report.total_items_checked == 2

    (valid_dir / "broken_valid.json").write_text('{"mode": "bad"}', encoding="utf-8")
    (invalid_dir / "accepted.json").write_text('{"mode": "ok"}', encoding="utf-8")
    (invalid_dir / "silent.json").write_text('{"mode": "silent-bad"}', encoding="utf-8")
    (invalid_dir / "hang.json").write_text('{"mode": "hang"}', encoding="utf-8")
    mixed = validate_config_corpus(
        lambda p: (sys.executable, str(validator), str(p)),
        valid_dir,
        invalid_dir,
        timeout=1.5,
    )
    assert not mixed.passed
    failed_names = {c.name for c in mixed.failed_checks}
    assert failed_names == {
        "valid:broken_valid.json",
        "invalid:accepted.json",
        "invalid:silent.json",
        "invalid:hang.json",
    }

    missing_valid = validate_config_corpus(
        lambda p: (sys.executable, str(validator), str(p)),
        tmp_path / "nope",
        invalid_dir,
    )
    assert not missing_valid.passed

    missing_invalid = validate_config_corpus(
        lambda p: (sys.executable, str(validator), str(p)),
        valid_dir,
        tmp_path / "nope",
    )
    assert not missing_invalid.passed

    empty_a = tmp_path / "empty_a"
    empty_b = tmp_path / "empty_b"
    empty_a.mkdir()
    empty_b.mkdir()
    empty_report = validate_config_corpus(
        lambda p: (sys.executable, str(validator), str(p)),
        empty_a,
        empty_b,
    )
    assert not empty_report.passed
    assert len(empty_report.failed_checks) == 2


def test_check_metrics_parity() -> None:
    """check_metrics_parity checks expected metrics, extra metrics, and empty inputs."""
    metrics = """
# HELP penguin_requests_total Total requests
# TYPE penguin_requests_total counter
penguin_requests_total{method="GET"} 42

# TYPE penguin_latency_seconds histogram
penguin_latency_seconds_bucket{le="0.5"} 10
penguin_extra_gauge 1
"""
    assert check_metrics_parity(
        ("penguin_requests_total", "penguin_latency_seconds"), metrics
    ).passed

    strict_fail = check_metrics_parity(
        ("penguin_requests_total", "penguin_latency_seconds"),
        metrics,
        allow_extra=False,
    )
    assert not strict_fail.passed
    assert "penguin_extra_gauge" in strict_fail.details["extra"]

    missing_fail = check_metrics_parity(("penguin_requests_total", "missing_metric"), metrics)
    assert not missing_fail.passed
    assert missing_fail.details["missing"] == ["missing_metric"]

    assert not check_metrics_parity((), metrics).passed
    assert not check_metrics_parity(("a",), "# only comments\n").passed


def test_check_cli_token_hygiene(tmp_path: Path) -> None:
    """check_cli_token_hygiene flags literal secrets without echoing their values."""
    assert check_cli_token_hygiene(
        ["app", "--token-env", "API_TOKEN", "--token", "$API_TOKEN"]
    ).passed
    assert check_cli_token_hygiene(["app", "--password", "[REDACTED]", "--secret="]).passed

    bad_argv = check_cli_token_hygiene(
        ["app", "--token", "plainsecretval", "--api-key=othersecretval", "ghp_" + "a" * 24]
    )
    assert not bad_argv.passed
    assert "plainsecretval" not in bad_argv.message
    assert "othersecretval" not in bad_argv.message
    assert len(bad_argv.details["violations"]) == 3

    assert not check_cli_token_hygiene([]).passed
    assert not check_cli_token_hygiene("").passed
    assert not check_cli_token_hygiene(tmp_path / "missing.sh").passed

    clean_script = tmp_path / "clean.sh"
    clean_script.write_text('mycli --token-env MY_TOKEN --password "${PASS}"\n', encoding="utf-8")
    assert check_cli_token_hygiene(clean_script).passed

    auth_scheme = "Bear" + "er"
    fake_tok = "sample_tok_" + "012345678901"
    bad_text = f'curl --token "leakvalue999" -H "Authorization: {auth_scheme} {fake_tok}"\n'
    bad_src = check_cli_token_hygiene(bad_text)
    assert not bad_src.passed
    assert "leakvalue999" not in bad_src.message
    assert fake_tok not in bad_src.message
