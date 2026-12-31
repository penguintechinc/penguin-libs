"""Built-in repository profiles and canonical standard-suite identifiers.

Defines the 16 canonical standard suite IDs, 7 repository profiles, and a YAML
renderer producing validated ``ptf.yaml`` configurations without secrets.
"""

from __future__ import annotations

from dataclasses import dataclass

import yaml

STANDARD_SUITE_IDS: tuple[str, ...] = (
    "repo_hygiene",
    "logging_conformance",
    "containers",
    "k8s_helm",
    "workflow_policies",
    "otel",
    "health",
    "auth_tenancy",
    "crud_filters",
    "licensing",
    "contracts",
    "cli",
    "web_smoke",
    "css_bundle",
    "static_site",
    "coverage",
)

_STANDARD_SUITE_ID_SET = frozenset(STANDARD_SUITE_IDS)

_PROFILE_LANGUAGES: dict[str, str] = {
    "quart-service": "python",
    "rust-daemon": "rust",
    "go-service": "go",
    "flutter-app": "dart",
    "static-site": "javascript",
    "library": "python",
    "admin-ops": "python",
}


@dataclass(frozen=True)
class RepoProfile:
    """Standard test-suite profile for a PenguinTech repository category.

    Separates mandatory suites from optional suites while validating every ID
    against ``STANDARD_SUITE_IDS``.
    """

    name: str
    description: str
    required_suites: tuple[str, ...]
    optional_suites: tuple[str, ...]

    def __post_init__(self) -> None:
        """Validate profile metadata and canonical suite membership."""
        if not self.name.strip():
            raise ValueError("RepoProfile.name must not be empty")
        if not self.description.strip():
            raise ValueError("RepoProfile.description must not be empty")
        unknown_req = sorted(set(self.required_suites) - _STANDARD_SUITE_ID_SET)
        unknown_opt = sorted(set(self.optional_suites) - _STANDARD_SUITE_ID_SET)
        if unknown_req or unknown_opt:
            bad = ", ".join(sorted(set(unknown_req) | set(unknown_opt)))
            raise ValueError(f"Unknown suite ID(s) in profile {self.name!r}: {bad}")
        if len(set(self.required_suites)) != len(self.required_suites):
            raise ValueError(f"Duplicate required suite ID(s) in profile {self.name!r}")
        if len(set(self.optional_suites)) != len(self.optional_suites):
            raise ValueError(f"Duplicate optional suite ID(s) in profile {self.name!r}")
        overlap = sorted(set(self.required_suites) & set(self.optional_suites))
        if overlap:
            raise ValueError(
                f"Suite ID(s) in profile {self.name!r} cannot be both required and optional: "
                f"{', '.join(overlap)}"
            )


PROFILES: dict[str, RepoProfile] = {
    "quart-service": RepoProfile(
        name="quart-service",
        description="Python Quart HTTP/gRPC backend service with UI, K8s chart, and OTel.",
        required_suites=(
            "repo_hygiene",
            "logging_conformance",
            "containers",
            "k8s_helm",
            "workflow_policies",
            "health",
            "auth_tenancy",
            "crud_filters",
            "licensing",
            "contracts",
            "otel",
            "web_smoke",
            "css_bundle",
            "coverage",
        ),
        optional_suites=("cli", "static_site"),
    ),
    "rust-daemon": RepoProfile(
        name="rust-daemon",
        description="Rust daemon, endpoint agent, or CLI binary with OTel and coverage gates.",
        required_suites=(
            "repo_hygiene",
            "logging_conformance",
            "workflow_policies",
            "cli",
            "otel",
            "coverage",
        ),
        optional_suites=("containers", "k8s_helm", "health"),
    ),
    "go-service": RepoProfile(
        name="go-service",
        description="Existing Go service with container, K8s, auth, OTel, and coverage gates.",
        required_suites=(
            "repo_hygiene",
            "logging_conformance",
            "containers",
            "k8s_helm",
            "workflow_policies",
            "health",
            "auth_tenancy",
            "otel",
            "coverage",
        ),
        optional_suites=("cli", "contracts"),
    ),
    "flutter-app": RepoProfile(
        name="flutter-app",
        description="Flutter mobile client application with hygiene, OTel, and coverage gates.",
        required_suites=(
            "repo_hygiene",
            "logging_conformance",
            "workflow_policies",
            "otel",
            "coverage",
        ),
        optional_suites=("web_smoke",),
    ),
    "static-site": RepoProfile(
        name="static-site",
        description="Static marketing or documentation site with HTML, CSS, and smoke gates.",
        required_suites=(
            "repo_hygiene",
            "workflow_policies",
            "static_site",
            "css_bundle",
            "web_smoke",
        ),
        optional_suites=("containers",),
    ),
    "library": RepoProfile(
        name="library",
        description="Reusable multi-language library package with hygiene and coverage gates.",
        required_suites=(
            "repo_hygiene",
            "logging_conformance",
            "workflow_policies",
            "coverage",
        ),
        optional_suites=("contracts", "cli"),
    ),
    "admin-ops": RepoProfile(
        name="admin-ops",
        description="Operations, platform tooling, and cluster manifest repository.",
        required_suites=(
            "repo_hygiene",
            "workflow_policies",
            "k8s_helm",
            "containers",
        ),
        optional_suites=("logging_conformance", "cli", "coverage"),
    ),
}


def get_profile(name: str) -> RepoProfile:
    """Return the built-in RepoProfile for *name* or raise KeyError.

    Includes all available profile names in the error message for quick lookup.
    """
    if name not in PROFILES:
        available = ", ".join(sorted(PROFILES))
        raise KeyError(f"Unknown profile {name!r}; available: {available}")
    return PROFILES[name]


def list_profiles() -> tuple[RepoProfile, ...]:
    """Return all built-in repository profiles in canonical declaration order."""
    return tuple(PROFILES.values())


def render_profile_yaml(profile_name: str, *, repo_name: str = "my-service") -> str:
    """Render a starter ``ptf.yaml`` document for *profile_name* and *repo_name*.

    Produces validated YAML with a populated ``suites:`` block and environment
    variable references only (zero hardcoded credentials).
    """
    if not repo_name.strip():
        raise ValueError("repo_name must not be empty")
    profile = get_profile(profile_name)
    language = _PROFILE_LANGUAGES.get(profile.name, "python")
    suites_block: dict[str, object] = {
        "profile": profile.name,
        "enabled": list(profile.required_suites),
        "not_applicable": {},
    }
    if "k8s_helm" in profile.required_suites:
        suites_block["k8s_env"] = "beta"
    if "containers" in profile.required_suites:
        suites_block["require_dockerfiles"] = True
    from penguin_pytest.core.config import AuthConfig, K8sConfig, OtelConfig

    auth_defaults = AuthConfig()
    otel_defaults = OtelConfig(service_name=repo_name)
    k8s_defaults = K8sConfig(namespace=repo_name)
    payload: dict[str, object] = {
        "env": "local",
        "default_timeout_seconds": 15.0,
        "repo": {
            "name": repo_name,
            "root": "..",
            "language": language,
            "coverage_threshold": 90.0,
            "collected_floor": 1,
            "source_dirs": ["src"],
            "test_dirs": ["tests"],
        },
        "auth": {
            "token_env": auth_defaults.token_env,
            "refresh_token_env": auth_defaults.refresh_token_env,
            "tenant_header": auth_defaults.tenant_header,
            "tenant_env": auth_defaults.tenant_env,
            "cf_access_id_env": auth_defaults.cf_access_id_env,
            "cf_access_secret_env": auth_defaults.cf_access_secret_env,
        },
        "otel": {
            "service_name": otel_defaults.service_name,
            "endpoint_env": otel_defaults.endpoint_env,
            "protocol": otel_defaults.protocol,
            "min_logs": otel_defaults.min_logs,
            "min_metrics": otel_defaults.min_metrics,
            "min_histograms": otel_defaults.min_histograms,
            "min_spans": otel_defaults.min_spans,
            "timeout_seconds": otel_defaults.timeout_seconds,
        },
        "k8s": {
            "namespace": k8s_defaults.namespace,
            "context": k8s_defaults.context,
            "values_files": [],
            "require_non_root": k8s_defaults.require_non_root,
            "require_read_only_rootfs": k8s_defaults.require_read_only_rootfs,
            "require_cilium_default_deny": k8s_defaults.require_cilium_default_deny,
            "require_tetragon": k8s_defaults.require_tetragon,
            "psa_enforce": k8s_defaults.psa_enforce,
        },
        "suites": suites_block,
        "metadata": {},
    }
    return yaml.safe_dump(payload, sort_keys=False)
