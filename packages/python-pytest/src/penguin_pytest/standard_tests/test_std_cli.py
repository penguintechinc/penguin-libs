"""Runnable pytest wrapper for the canonical ``cli`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories run CLI smoke and corpus gates via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.cli
def test_std_cli(ptf_config: TargetConfig) -> None:
    """Execute the standardized CLI smoke and hygiene gate against ``ptf_config``."""
    execute_pytest_standard_suite("cli", ptf_config)
