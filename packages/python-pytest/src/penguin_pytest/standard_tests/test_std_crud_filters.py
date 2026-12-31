"""Runnable pytest wrapper for the canonical ``crud_filters`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories test CRUD, filters, and paging via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.api
def test_std_crud_filters(ptf_config: TargetConfig) -> None:
    """Execute the standardized CRUD/filter/pagination gate against ``ptf_config``."""
    execute_pytest_standard_suite("crud_filters", ptf_config)
