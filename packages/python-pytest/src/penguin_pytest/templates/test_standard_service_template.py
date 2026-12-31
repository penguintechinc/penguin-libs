"""Starter standardized service test template using ``penguin_pytest``.

Copy into ``tests/test_standard_service.py`` and run with
``pytest --ptf-config tests/ptf.yaml``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import (
    execute_pytest_standard_suite,
    resolve_active_suites,
)


@pytest.mark.smoke
def test_profile_resolves_active_suites(ptf_config: TargetConfig) -> None:
    """Fail loudly when the configured profile resolves zero active suites."""
    active, _ = resolve_active_suites(ptf_config)
    if not active:
        raise AssertionError("Expected at least one active standardized suite")


@pytest.mark.security
def test_service_repo_hygiene(ptf_config: TargetConfig) -> None:
    """Run the standardized repository hygiene suite against ``ptf_config``."""
    execute_pytest_standard_suite("repo_hygiene", ptf_config)


@pytest.mark.otel
def test_service_logging_conformance(ptf_config: TargetConfig) -> None:
    """Run the standardized logging conformance suite against ``ptf_config``."""
    execute_pytest_standard_suite("logging_conformance", ptf_config)


@pytest.mark.smoke
def test_service_health(ptf_config: TargetConfig) -> None:
    """Run the standardized HTTP health probe suite against ``ptf_config``."""
    execute_pytest_standard_suite("health", ptf_config)
