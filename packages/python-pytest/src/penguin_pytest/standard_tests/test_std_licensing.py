"""Runnable pytest wrapper for the canonical ``licensing`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories verify licensing bypass and probes via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.api
def test_std_licensing(ptf_config: TargetConfig) -> None:
    """Execute the standardized licensing and flag gate against ``ptf_config``."""
    execute_pytest_standard_suite("licensing", ptf_config)
