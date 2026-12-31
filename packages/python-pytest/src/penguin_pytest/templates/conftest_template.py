"""Starter pytest conftest template wired to ``penguin_pytest``.

Copy into ``tests/conftest.py`` and adapt fixtures to your repository while
keeping credentials strictly in environment variables.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from penguin_pytest.api.auth_tenancy import EphemeralJwtFactory
from penguin_pytest.api.http_client import HttpClient
from penguin_pytest.core.config import TargetConfig
from penguin_pytest.core.plugin import cmd_runner, git_sandbox, ptf_config, sabotage_runner
from penguin_pytest.infra.otel_sink import OtlpHttpSink

__all__ = [
    "cmd_runner",
    "git_sandbox",
    "http_client",
    "jwt_factory",
    "otlp_sink",
    "ptf_config",
    "sabotage_runner",
]


@pytest.fixture
def jwt_factory(ptf_config: TargetConfig) -> EphemeralJwtFactory:
    """Create a per-test ephemeral JWT factory without hardcoded secrets."""
    return EphemeralJwtFactory(
        issuer=ptf_config.auth.oidc_issuer or "https://auth.penguintech.test",
        audience=ptf_config.auth.expected_audience or "penguintech-api",
    )


@pytest.fixture
def http_client(ptf_config: TargetConfig) -> HttpClient:
    """Build an HttpClient targeting the configured primary service."""
    service = ptf_config.primary_service
    if service is None or not service.base_url:
        pytest.skip("No primary service base_url configured in ptf.yaml")
    return HttpClient.from_service(service, auth_config=ptf_config.auth)


@pytest.fixture
def otlp_sink() -> Iterator[OtlpHttpSink]:
    """Yield an ephemeral loopback OTLP/HTTP sink bound to 127.0.0.1:0."""
    with OtlpHttpSink() as sink:
        yield sink
