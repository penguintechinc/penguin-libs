"""Runnable pytest wrapper for the canonical ``logging_conformance`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories enforce sanctioned logging imports via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.otel
def test_std_logging_conformance(ptf_config: TargetConfig) -> None:
    """Execute the standardized logging conformance gate against ``ptf_config``."""
    execute_pytest_standard_suite("logging_conformance", ptf_config)
