"""Runnable pytest wrapper for the canonical ``k8s_helm`` suite.

Delegates to ``execute_pytest_standard_suite`` using the active ``ptf_config``
fixture so repositories enforce Kubernetes security baselines via ``--pyargs``.
"""

from __future__ import annotations

import pytest

from penguin_pytest.core.config import TargetConfig
from penguin_pytest.standard_tests.registry import execute_pytest_standard_suite


@pytest.mark.k8s
def test_std_k8s_helm(ptf_config: TargetConfig) -> None:
    """Execute the standardized Kubernetes/Helm gate against ``ptf_config``."""
    execute_pytest_standard_suite("k8s_helm", ptf_config)
