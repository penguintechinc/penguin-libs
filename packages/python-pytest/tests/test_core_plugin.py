"""Unit and subprocess tests for the penguin-pytest pytest plugin."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from penguin_pytest.core.config import from_env
from penguin_pytest.core.plugin import (
    _COLLECTED_COUNT_KEY,
    STANDARD_MARKERS,
    _apply_cli_overrides,
    _resolve_floor_option,
    evaluate_collected_floor,
    pytest_sessionfinish,
)
from penguin_pytest.core.results import CheckStatus
from penguin_pytest.core.sabotage import SabotageRunner
from penguin_pytest.core.sandbox import GitSandbox
from penguin_pytest.core.subprocess_runner import SubprocessRunner


def test_standard_markers_and_fixtures(
    git_sandbox: GitSandbox,
    sabotage_runner: SabotageRunner,
    cmd_runner: SubprocessRunner,
) -> None:
    """Verify plugin fixtures are injected and all 10 standard markers exist."""
    marker_names = {name for name, _ in STANDARD_MARKERS}
    assert marker_names == {
        "smoke",
        "unit",
        "integration",
        "api",
        "e2e",
        "security",
        "otel",
        "k8s",
        "sabotage",
        "cli",
    }
    assert git_sandbox.root.is_dir()
    assert isinstance(sabotage_runner, SabotageRunner)
    assert isinstance(cmd_runner, SubprocessRunner)


def test_evaluate_collected_floor() -> None:
    """Verify collection-floor helper rejects zero, negative floor, and shortfalls."""
    with pytest.raises(ValueError, match="must be positive"):
        evaluate_collected_floor(5, 0)
    zero = evaluate_collected_floor(0, 3)
    assert zero.status is CheckStatus.FAIL
    assert zero.items_checked == 0
    low = evaluate_collected_floor(2, 5)
    assert low.status is CheckStatus.FAIL
    assert low.items_checked == 2
    ok = evaluate_collected_floor(5, 5)
    assert ok.status is CheckStatus.PASS
    assert ok.items_checked == 5


def test_plugin_helpers_direct(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Directly test floor resolution, sessionfinish exit codes, and CLI overrides."""

    class _FakeConfig:
        def __init__(self, cli_floor: int | None) -> None:
            self._cli_floor = cli_floor
            self.stash = pytest.Stash()

        def getoption(self, name: str) -> int | None:
            return self._cli_floor if name == "ptf_collected_floor" else None

    class _FakeSession:
        def __init__(self, cli_floor: int | None, collected: int) -> None:
            self.config = _FakeConfig(cli_floor)
            self.config.stash[_COLLECTED_COUNT_KEY] = collected
            self.exitstatus: int | pytest.ExitCode = int(pytest.ExitCode.OK)

    monkeypatch.delenv("PTF_COLLECTED_FLOOR", raising=False)
    assert _resolve_floor_option(_FakeConfig(None)) is None  # type: ignore[arg-type]
    assert _resolve_floor_option(_FakeConfig(4)) == 4  # type: ignore[arg-type]
    monkeypatch.setenv("PTF_COLLECTED_FLOOR", "7")
    assert _resolve_floor_option(_FakeConfig(None)) == 7  # type: ignore[arg-type]
    monkeypatch.setenv("PTF_COLLECTED_FLOOR", "bad")
    with pytest.raises(ValueError, match="Invalid PTF_COLLECTED_FLOOR"):
        _resolve_floor_option(_FakeConfig(None))  # type: ignore[arg-type]

    bad_session = _FakeSession(None, 5)
    pytest_sessionfinish(bad_session, int(pytest.ExitCode.OK))  # type: ignore[arg-type]
    assert bad_session.exitstatus == pytest.ExitCode.USAGE_ERROR

    monkeypatch.delenv("PTF_COLLECTED_FLOOR", raising=False)
    none_session = _FakeSession(None, 0)
    pytest_sessionfinish(none_session, int(pytest.ExitCode.OK))  # type: ignore[arg-type]
    assert none_session.exitstatus == int(pytest.ExitCode.OK)

    neg_session = _FakeSession(-2, 1)
    pytest_sessionfinish(neg_session, int(pytest.ExitCode.OK))  # type: ignore[arg-type]
    assert neg_session.exitstatus == pytest.ExitCode.USAGE_ERROR

    short_session = _FakeSession(5, 2)
    pytest_sessionfinish(short_session, int(pytest.ExitCode.OK))  # type: ignore[arg-type]
    assert short_session.exitstatus == pytest.ExitCode.TESTS_FAILED

    ok_session = _FakeSession(2, 3)
    pytest_sessionfinish(ok_session, int(pytest.ExitCode.OK))  # type: ignore[arg-type]
    assert ok_session.exitstatus == int(pytest.ExitCode.OK)

    base_empty = from_env({})
    over_empty = _apply_cli_overrides(
        base_empty,
        repo_override=str(tmp_path),
        base_url_override="http://127.0.0.1:9000",
    )
    assert over_empty.repo.root == tmp_path.resolve()
    assert over_empty.primary_service is not None
    assert over_empty.primary_service.base_url == "http://127.0.0.1:9000"

    over_existing = _apply_cli_overrides(
        over_empty,
        repo_override=None,
        base_url_override="http://127.0.0.1:9001",
    )
    assert over_existing.primary_service is not None
    assert over_existing.primary_service.base_url == "http://127.0.0.1:9001"


def test_plugin_cli_options_and_collected_floor_subprocess(tmp_path: Path) -> None:
    """Verify real pytest runs honor --ptf-config, overrides, and floor guards."""
    src_dir = Path(__file__).resolve().parents[1] / "src"
    cfg_file = tmp_path / "ptf.yaml"
    cfg_file.write_text(
        """
services:
  api:
    name: demo
    base_url: http://old.example.invalid
""",
        encoding="utf-8",
    )
    sample_test = tmp_path / "test_sample.py"
    sample_test.write_text(
        """
import pytest

@pytest.mark.smoke
def test_cfg(ptf_config):
    assert ptf_config.primary_service.base_url == "http://override.example.invalid"
    assert ptf_config.repo.root.name == "override-root"
""",
        encoding="utf-8",
    )
    override_root = tmp_path / "override-root"
    override_root.mkdir()
    base_env = {**os.environ, "PYTHONPATH": str(src_dir)}
    runner = SubprocessRunner(base_env=base_env)

    # Passes when collected tests meet floor and applies CLI overrides.
    ok_res = runner.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--ptf-config",
            str(cfg_file),
            "--ptf-repo",
            str(override_root),
            "--ptf-base-url",
            "http://override.example.invalid",
            "--ptf-collected-floor",
            "1",
            str(sample_test),
        ],
        cwd=tmp_path,
    )
    assert ok_res.ok is True, f"{ok_res.stdout}\n{ok_res.stderr}"

    # Fails when collected tests fall below --ptf-collected-floor.
    fail_res = runner.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--ptf-config",
            str(cfg_file),
            "--ptf-repo",
            str(override_root),
            "--ptf-base-url",
            "http://override.example.invalid",
            "--ptf-collected-floor",
            "5",
            str(sample_test),
        ],
        cwd=tmp_path,
    )
    assert fail_res.returncode == pytest.ExitCode.TESTS_FAILED
    assert "below required floor 5" in fail_res.stderr

    # Honors PTF_COLLECTED_FLOOR env var and rejects non-integer / negative values.
    env_fail = runner.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--ptf-base-url",
            "http://override.example.invalid",
            "--ptf-repo",
            str(override_root),
            str(sample_test),
        ],
        cwd=tmp_path,
        env={"PTF_COLLECTED_FLOOR": "3"},
    )
    assert env_fail.returncode == pytest.ExitCode.TESTS_FAILED

    bad_env = runner.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--collect-only",
            str(sample_test),
        ],
        cwd=tmp_path,
        env={"PTF_COLLECTED_FLOOR": "nope"},
    )
    assert bad_env.returncode == pytest.ExitCode.USAGE_ERROR

    neg_floor = runner.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:penguin_pytest",
            "-p",
            "penguin_pytest.core.plugin",
            "--ptf-collected-floor",
            "-1",
            "--collect-only",
            str(sample_test),
        ],
        cwd=tmp_path,
    )
    assert neg_floor.returncode == pytest.ExitCode.USAGE_ERROR


def test_plugin_mock_fixtures_bound_and_usable(
    mock_http_server: object,
    mock_oauth2_server: object,
    mock_license_server: object,
    mock_webhook_sink: object,
    fake_bin_dir: object,
    mock_tcp_server: object,
) -> None:
    """Verify all 6 cross-language mock fixtures yield entered loopback instances."""
    from penguin_pytest.mocks import (
        FakeBinaryDir,
        MockLicenseServer,
        MockOAuth2Server,
        MockWebhookSink,
        ScriptedHttpServer,
        ScriptedTcpServer,
    )

    assert isinstance(mock_http_server, ScriptedHttpServer)
    assert mock_http_server.base_url.startswith("http://127.0.0.1:")
    assert isinstance(mock_oauth2_server, MockOAuth2Server)
    assert mock_oauth2_server.issuer_url.startswith("http://127.0.0.1:")
    assert isinstance(mock_license_server, MockLicenseServer)
    assert mock_license_server.base_url.startswith("http://127.0.0.1:")
    assert isinstance(mock_webhook_sink, MockWebhookSink)
    assert mock_webhook_sink.url.startswith("http://127.0.0.1:")
    assert isinstance(fake_bin_dir, FakeBinaryDir)
    assert fake_bin_dir.bin_dir.is_dir()
    assert isinstance(mock_tcp_server, ScriptedTcpServer)
    assert mock_tcp_server.host == "127.0.0.1"
    assert mock_tcp_server.port > 0
