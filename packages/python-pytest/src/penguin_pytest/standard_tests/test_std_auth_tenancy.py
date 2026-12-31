"""Runnable pytest wrapper for the canonical ``auth_tenancy`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories verify JWT, tenancy, and DTO gates via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.security
def test_std_auth_tenancy(ptf_config: TargetConfig) -> None:
    """Execute the standardized auth/tenancy gate against ``ptf_config``."""
    execute_pytest_standard_suite("auth_tenancy", ptf_config)
