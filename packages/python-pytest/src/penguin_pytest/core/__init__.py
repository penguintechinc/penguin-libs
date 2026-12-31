"""Core foundation exports for penguin-pytest.

Re-exports configuration, structured results, fail-loud assertions, git
sandbox isolation, sabotage mutation runner, subprocess execution, and pytest
plugin helpers.
"""

from penguin_pytest.core.assertions import (
    ThresholdOp,
    assert_all_checks,
    assert_contains,
    assert_exact_fields,
    assert_masked_token,
    assert_no_pii_leak,
    assert_not_contains,
    assert_regex,
    assert_status_code,
    assert_threshold,
    assert_uuid_not_int,
)
from penguin_pytest.core.config import (
    AuthConfig,
    CoverageTargetConfig,
    K8sConfig,
    OtelConfig,
    RepoConfig,
    ServiceConfig,
    StandardSuitesConfig,
    TargetConfig,
    from_env,
    load_config,
)
from penguin_pytest.core.plugin import (
    STANDARD_MARKERS,
    cmd_runner,
    evaluate_collected_floor,
    git_sandbox,
    ptf_config,
    sabotage_runner,
)
from penguin_pytest.core.profiles import (
    PROFILES,
    STANDARD_SUITE_IDS,
    RepoProfile,
    get_profile,
    list_profiles,
    render_profile_yaml,
)
from penguin_pytest.core.results import (
    CheckResult,
    CheckStatus,
    GateReport,
)
from penguin_pytest.core.sabotage import (
    Mutant,
    SabotageRunner,
    tree_digest,
)
from penguin_pytest.core.sandbox import (
    POISON_GIT_VARS,
    DecoyRepo,
    GitSandbox,
    RepoSnapshot,
    SandboxEscapeError,
    snapshot_repo,
)
from penguin_pytest.core.subprocess_runner import (
    DEFAULT_SECRET_KEY_PATTERN,
    CommandResult,
    SubprocessRunner,
    redact_env,
    redact_text,
)

__all__ = [
    "DEFAULT_SECRET_KEY_PATTERN",
    "POISON_GIT_VARS",
    "PROFILES",
    "STANDARD_MARKERS",
    "STANDARD_SUITE_IDS",
    "AuthConfig",
    "CheckResult",
    "CheckStatus",
    "CommandResult",
    "CoverageTargetConfig",
    "DecoyRepo",
    "GateReport",
    "GitSandbox",
    "K8sConfig",
    "Mutant",
    "OtelConfig",
    "RepoConfig",
    "RepoProfile",
    "RepoSnapshot",
    "SabotageRunner",
    "SandboxEscapeError",
    "ServiceConfig",
    "StandardSuitesConfig",
    "SubprocessRunner",
    "TargetConfig",
    "ThresholdOp",
    "assert_all_checks",
    "assert_contains",
    "assert_exact_fields",
    "assert_masked_token",
    "assert_no_pii_leak",
    "assert_not_contains",
    "assert_regex",
    "assert_status_code",
    "assert_threshold",
    "assert_uuid_not_int",
    "cmd_runner",
    "evaluate_collected_floor",
    "from_env",
    "get_profile",
    "git_sandbox",
    "list_profiles",
    "load_config",
    "ptf_config",
    "redact_env",
    "redact_text",
    "render_profile_yaml",
    "sabotage_runner",
    "snapshot_repo",
    "tree_digest",
]
