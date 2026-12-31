"""Runnable pytest wrapper for the canonical ``web_smoke`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories execute HTTP web smoke checks via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.smoke
def test_std_web_smoke(ptf_config: TargetConfig) -> None:
    """Execute the standardized HTTP web smoke gate against ``ptf_config``."""
    execute_pytest_standard_suite("web_smoke", ptf_config)
