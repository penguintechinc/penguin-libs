"""Pytest plugin providing standard markers, options, fixtures, and floor guard.

Registers PenguinTech test markers, target config loading, git sandbox,
sabotage runner, subprocess runner, and an anti-silent-skip collection-floor
check inspired by `waddleai/scripts/check_collected_floor.sh`.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from penguin_pytest.mocks.cli_shim import FakeBinaryDir
    from penguin_pytest.mocks.http_server import ScriptedHttpServer
    from penguin_pytest.mocks.license_server import MockLicenseServer
    from penguin_pytest.mocks.oauth2_server import MockOAuth2Server
    from penguin_pytest.mocks.tcp_server import ScriptedTcpServer
    from penguin_pytest.mocks.webhook_sink import MockWebhookSink

from penguin_pytest.core.config import (
    RepoConfig,
    ServiceConfig,
    TargetConfig,
    from_env,
    load_config,
)
from penguin_pytest.core.results import CheckResult, CheckStatus
from penguin_pytest.core.sabotage import SabotageRunner
from penguin_pytest.core.sandbox import GitSandbox
from penguin_pytest.core.subprocess_runner import SubprocessRunner

STANDARD_MARKERS: tuple[tuple[str, str], ...] = (
    ("smoke", "Fast build, health, and telemetry smoke tests"),
    ("unit", "Isolated unit tests requiring no external services"),
    ("integration", "Multi-component or real backing-service tests"),
    ("api", "HTTP, REST, or gRPC API contract and CRUD tests"),
    ("e2e", "End-to-end user workflow tests"),
    ("security", "Auth, tenancy, PII, secret-masking, and hardening tests"),
    ("otel", "OpenTelemetry log, metric, histogram, and trace tests"),
    ("k8s", "Kubernetes, Helm, Kyverno, Tetragon, and Cilium tests"),
    ("sabotage", "Mutation proofs verifying gates fail when invariants break"),
    ("cli", "CLI and subprocess contract tests"),
)

_COLLECTED_COUNT_KEY = pytest.StashKey[int]()


def evaluate_collected_floor(collected: int, floor: int) -> CheckResult:
    """Compare collected pytest item count against a required minimum floor.

    Fails loudly when collected items fall below the floor or equal zero.
    """
    if floor <= 0:
        raise ValueError(f"collected floor must be positive, got {floor!r}")
    if collected <= 0:
        return CheckResult(
            name="collected-floor",
            status=CheckStatus.FAIL,
            items_checked=0,
            message=f"Collected 0 test(s), below required floor {floor}",
            details={"collected": collected, "floor": floor},
        )
    if collected < floor:
        return CheckResult(
            name="collected-floor",
            status=CheckStatus.FAIL,
            items_checked=collected,
            message=f"Collected {collected} test(s), below required floor {floor}",
            details={"collected": collected, "floor": floor},
        )
    return CheckResult(
        name="collected-floor",
        status=CheckStatus.PASS,
        items_checked=collected,
        message=f"Collected {collected} test(s) (floor={floor})",
        details={"collected": collected, "floor": floor},
    )


def _resolve_floor_option(config: pytest.Config) -> int | None:
    """Resolve the active collection floor from CLI option or PTF_COLLECTED_FLOOR."""
    cli_floor = config.getoption("ptf_collected_floor")
    if cli_floor is not None:
        return int(cli_floor)
    env_floor = os.environ.get("PTF_COLLECTED_FLOOR")
    if env_floor is None or env_floor == "":
        return None
    try:
        parsed = int(env_floor)
    except ValueError as exc:
        raise ValueError(f"Invalid PTF_COLLECTED_FLOOR={env_floor!r}: must be integer") from exc
    return parsed


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register penguin-pytest CLI options on pytest's parser."""
    group = parser.getgroup("penguin-pytest")
    group.addoption(
        "--ptf-config",
        action="store",
        default=None,
        dest="ptf_config",
        help="Path to a penguin-pytest YAML target config file.",
    )
    group.addoption(
        "--ptf-repo",
        action="store",
        default=None,
        dest="ptf_repo",
        help="Override the target repository root path.",
    )
    group.addoption(
        "--ptf-base-url",
        action="store",
        default=None,
        dest="ptf_base_url",
        help="Override the primary service base URL.",
    )
    group.addoption(
        "--ptf-collected-floor",
        action="store",
        type=int,
        default=None,
        dest="ptf_collected_floor",
        help="Fail the pytest session if fewer than N tests are collected.",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register all standard PenguinTech pytest markers."""
    for name, description in STANDARD_MARKERS:
        config.addinivalue_line("markers", f"{name}: {description}")


def pytest_collection_finish(session: pytest.Session) -> None:
    """Record the number of collected test items for floor verification."""
    session.config.stash[_COLLECTED_COUNT_KEY] = len(session.items)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the session when collected tests fall below the configured floor."""
    try:
        floor = _resolve_floor_option(session.config)
    except ValueError as exc:
        sys.stderr.write(f"ptf: {exc}\n")
        session.exitstatus = pytest.ExitCode.USAGE_ERROR
        return

    if floor is None or floor == 0:
        return
    if floor < 0:
        sys.stderr.write(f"ptf: collected floor must be non-negative, got {floor}\n")
        session.exitstatus = pytest.ExitCode.USAGE_ERROR
        return

    collected = session.config.stash.get(_COLLECTED_COUNT_KEY, 0)
    result = evaluate_collected_floor(collected, floor)
    if not result.passed:
        sys.stderr.write(f"ptf: {result.message}\n")
        if exitstatus in (int(pytest.ExitCode.OK), int(pytest.ExitCode.NO_TESTS_COLLECTED)):
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


def _apply_cli_overrides(
    base: TargetConfig,
    *,
    repo_override: str | None,
    base_url_override: str | None,
) -> TargetConfig:
    """Apply `--ptf-repo` and `--ptf-base-url` overrides onto a TargetConfig."""
    repo = base.repo
    if repo_override:
        repo = RepoConfig(
            name=repo.name,
            root=Path(repo_override).resolve(),
            language=repo.language,
            release_branch=repo.release_branch,
            coverage_threshold=repo.coverage_threshold,
            collected_floor=repo.collected_floor,
            source_dirs=repo.source_dirs,
            test_dirs=repo.test_dirs,
        )
    services = dict(base.services)
    if base_url_override:
        if services:
            first_key = next(iter(services))
            primary = services[first_key]
            services[first_key] = ServiceConfig(
                name=primary.name,
                base_url=base_url_override,
                health_path=primary.health_path,
                ready_path=primary.ready_path,
                timeout_seconds=primary.timeout_seconds,
                grpc_target=primary.grpc_target,
                verify_tls=primary.verify_tls,
                extra=primary.extra,
            )
        else:
            services["default"] = ServiceConfig(
                name="default",
                base_url=base_url_override,
                timeout_seconds=base.default_timeout_seconds,
            )
    return TargetConfig(
        repo=repo,
        services=services,
        auth=base.auth,
        otel=base.otel,
        k8s=base.k8s,
        suites=base.suites,
        env=base.env,
        default_timeout_seconds=base.default_timeout_seconds,
        metadata=dict(base.metadata),
    )


@pytest.fixture
def ptf_config(request: pytest.FixtureRequest) -> TargetConfig:
    """Load TargetConfig from `--ptf-config` or environment with CLI overrides."""
    config_path = request.config.getoption("ptf_config")
    base = load_config(config_path) if config_path else from_env()
    return _apply_cli_overrides(
        base,
        repo_override=request.config.getoption("ptf_repo"),
        base_url_override=request.config.getoption("ptf_base_url"),
    )


@pytest.fixture
def git_sandbox() -> Iterator[GitSandbox]:
    """Yield an entered GitSandbox with scrubbed GIT_* env and automatic cleanup."""
    with GitSandbox() as sandbox:
        yield sandbox


@pytest.fixture
def sabotage_runner() -> SabotageRunner:
    """Return a SabotageRunner for mutation-proof tests."""
    return SabotageRunner()


@pytest.fixture
def cmd_runner() -> SubprocessRunner:
    """Return a hermetic SubprocessRunner with GIT_* scrubbing and redaction."""
    return SubprocessRunner()


@pytest.fixture
def mock_http_server() -> Iterator[ScriptedHttpServer]:
    """Yield a started loopback ScriptedHttpServer bound to 127.0.0.1:0."""
    from penguin_pytest.mocks.http_server import ScriptedHttpServer

    with ScriptedHttpServer() as server:
        yield server


@pytest.fixture
def mock_oauth2_server() -> Iterator[MockOAuth2Server]:
    """Yield a started loopback MockOAuth2Server bound to 127.0.0.1:0."""
    from penguin_pytest.mocks.oauth2_server import MockOAuth2Server

    with MockOAuth2Server() as server:
        yield server


@pytest.fixture
def mock_license_server() -> Iterator[MockLicenseServer]:
    """Yield a started loopback MockLicenseServer bound to 127.0.0.1:0."""
    from penguin_pytest.mocks.license_server import MockLicenseServer

    with MockLicenseServer() as server:
        yield server


@pytest.fixture
def mock_webhook_sink() -> Iterator[MockWebhookSink]:
    """Yield a started loopback MockWebhookSink bound to 127.0.0.1:0."""
    from penguin_pytest.mocks.webhook_sink import MockWebhookSink

    with MockWebhookSink() as sink:
        yield sink


@pytest.fixture
def fake_bin_dir() -> Iterator[FakeBinaryDir]:
    """Yield an entered FakeBinaryDir populated with executable CLI shims."""
    from penguin_pytest.mocks.cli_shim import FakeBinaryDir

    with FakeBinaryDir() as bin_dir:
        yield bin_dir


@pytest.fixture
def mock_tcp_server() -> Iterator[ScriptedTcpServer]:
    """Yield a started loopback ScriptedTcpServer bound to 127.0.0.1:0."""
    from penguin_pytest.mocks.tcp_server import ScriptedTcpServer

    with ScriptedTcpServer() as server:
        yield server
