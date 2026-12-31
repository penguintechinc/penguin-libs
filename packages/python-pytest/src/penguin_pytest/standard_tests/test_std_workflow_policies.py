"""Runnable pytest wrapper for the canonical ``workflow_policies`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories validate GitHub Actions policies via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.security
def test_std_workflow_policies(ptf_config: TargetConfig) -> None:
    """Execute the standardized workflow-policy gate against ``ptf_config``."""
    execute_pytest_standard_suite("workflow_policies", ptf_config)
