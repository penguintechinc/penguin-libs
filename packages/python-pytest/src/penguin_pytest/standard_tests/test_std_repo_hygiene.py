"""Runnable pytest wrapper for the canonical ``repo_hygiene`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories can run the gate via ``--pyargs`` without boilerplate.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.security
def test_std_repo_hygiene(ptf_config: TargetConfig) -> None:
    """Execute the standardized repository hygiene gate against ``ptf_config``."""
    execute_pytest_standard_suite("repo_hygiene", ptf_config)
