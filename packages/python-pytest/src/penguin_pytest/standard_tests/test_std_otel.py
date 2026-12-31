"""Runnable pytest wrapper for the canonical ``otel`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories verify OTel emission thresholds via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.otel
def test_std_otel(ptf_config: TargetConfig) -> None:
    """Execute the standardized OTel emission gate against ``ptf_config``."""
    execute_pytest_standard_suite("otel", ptf_config)
