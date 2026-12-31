"""Runnable pytest wrapper for the canonical ``css_bundle`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories verify stylesheet class presence via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.smoke
def test_std_css_bundle(ptf_config: TargetConfig) -> None:
    """Execute the standardized CSS bundle gate against ``ptf_config``."""
    execute_pytest_standard_suite("css_bundle", ptf_config)
