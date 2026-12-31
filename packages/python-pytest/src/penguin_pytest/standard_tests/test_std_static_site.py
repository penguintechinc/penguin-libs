"""Runnable pytest wrapper for the canonical ``static_site`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories audit static HTML builds via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.smoke
def test_std_static_site(ptf_config: TargetConfig) -> None:
    """Execute the standardized static-site audit gate against ``ptf_config``."""
    execute_pytest_standard_suite("static_site", ptf_config)
