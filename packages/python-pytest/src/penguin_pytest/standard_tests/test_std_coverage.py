"""Runnable pytest wrapper for the canonical ``coverage`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories enforce native coverage thresholds via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.unit
def test_std_coverage(ptf_config: TargetConfig) -> None:
    """Execute the standardized coverage-report gate against ``ptf_config``."""
    execute_pytest_standard_suite("coverage", ptf_config)
