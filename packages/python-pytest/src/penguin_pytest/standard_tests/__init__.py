"""Drop-in runnable standardized test suites for PenguinTech repositories.

Re-exports the suite registry, active-suite resolver, aggregate runner, and
pytest execution entry point used across ``test_std_*.py`` modules.
"""

from penguin_pytest.standard_tests.registry import (
    STANDARD_SUITE_REGISTRY,
    StandardSuiteSpec,
    execute_pytest_standard_suite,
    resolve_active_suites,
    run_standard_suites,
)

__all__ = [
    "STANDARD_SUITE_REGISTRY",
    "StandardSuiteSpec",
    "execute_pytest_standard_suite",
    "resolve_active_suites",
    "run_standard_suites",
]
